import json
import numpy as np
import pandas as pd
from mlng_ai.validate_company_online import evaluate, POLICY


def data():
    rng = np.random.default_rng(7)
    rows = []
    for domain in ('A', 'B'):
        for group in range(5):
            for i in range(40):
                x = rng.normal()
                rows.append(dict(domain=domain, group=f'{domain}-{group}', x=x,
                                 z=rng.normal(), y=int(x > 0)))
    return pd.DataFrame(rows)


def test_threshold_is_frozen_against_test_labels_and_groups_do_not_overlap(tmp_path):
    d = data()
    first = evaluate(d, 'test', tmp_path)['folds'][0]
    test_groups = first['split']['test']['groups']
    changed = d.copy()
    mask = changed.group.isin(test_groups)
    changed.loc[mask, 'y'] = 1-changed.loc[mask, 'y']
    second = evaluate(changed, 'changed', tmp_path)['folds'][0]
    assert first['candidates']['online']['threshold'] == second['candidates']['online']['threshold']
    assert first['candidates']['online']['validation'] == second['candidates']['online']['validation']
    groups = [set(first['split'][s]['groups']) for s in ('train','validation','test')]
    assert not (groups[0]&groups[1] or groups[0]&groups[2] or groups[1]&groups[2])
    assert json.loads((tmp_path/'test-A-candidate.json').read_text())['research_only'] is True


def test_small_group_count_cannot_pass(tmp_path):
    result = evaluate(data().query("group in ['A-0','B-0']"), 'small', tmp_path)
    assert not any(f['passed'] for f in result['folds'])
    assert POLICY['max_fpr'] == .1 and POLICY['min_recall'] == .5
