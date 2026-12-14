import copy
import hashlib
import json

import numpy as np
import pytest

from mlng_ai.pilot import PilotEngine, press_features, write_json


@pytest.fixture
def installed(tmp_path):
    release = tmp_path/'release'
    write_json(release/'routes.json', {})
    write_json(release/'examples'/'pressfit.json',payload())
    write_json(release/'release.json', {'id':'test-release', 'processes':{'pressfit':{}},
               'routes_sha256':hashlib.sha256((release/'routes.json').read_bytes()).hexdigest()})
    pointer = {'release':str(release),'sha256':hashlib.sha256((release/'release.json').read_bytes()).hexdigest()}
    write_json(tmp_path/'A'/'pilot-active.json', pointer)
    write_json(tmp_path/'B'/'pilot-active.json', pointer)
    return PilotEngine(tmp_path/'A'), PilotEngine(tmp_path/'B')


def payload(i=0):
    return {'process':'pressfit','cycle_id':str(i),'lot_id':'L'+str(i//15),
            'context':{'machine_id':'M','part_number':'P','program':'v1'},
            'rows':[{'units':{'force':'N','displacement':'mm'},'force':np.linspace(0,80+(i%5),16).tolist(),
                     'displacement':np.linspace(0,8,16).tolist()}]}


def test_pressfit_rejects_wrong_units_return_stroke_and_nonfinite():
    row = payload()['rows'][0]
    assert press_features(row)['travel_mm'] == 8
    for change in ({'units':{'force':'kN','displacement':'mm'}},
                   {'displacement':list(reversed(row['displacement']))},
                   {'force':[float('nan')]*16}):
        with pytest.raises(ValueError):
            press_features({**row, **change})


def test_event_idempotency_and_tenant_isolation(installed):
    a,b = installed
    first = a.submit(payload())
    assert first['mode'] == 'needs_normal_reference'
    assert a.submit(payload()) == first
    altered = payload(); altered['rows'][0]['force'][1] += 2
    with pytest.raises(ValueError, match='different input'):
        a.submit(altered)
    with pytest.raises(ValueError, match='Unknown cycle'):
        b.feedback('0','pass','operator','inspection-1')
    with pytest.raises(ValueError, match='Independent inspection'):
        a.feedback('0','pass','operator','')
    assert b.status()['counts']['events'] == 0


def test_confirmed_normal_learning_is_explicit_grouped_and_local(installed):
    a,b = installed
    for i in range(45):
        a.submit(payload(i))
        a.feedback(str(i),'pass','inspector','inspection-'+str(i))
    assert a.predict('pressfit', payload()['rows'], payload()['context'])['rows'][0]['alert'] is None
    reference = a.calibrate(payload()['context'])
    assert not set(reference['training_events']) & set(reference['calibration_events'])
    assert {int(x)//15 for x in reference['training_events']}.isdisjoint({int(x)//15 for x in reference['calibration_events']})
    unusual = copy.deepcopy(payload(99)); unusual['rows'][0]['force'] = [x*10 for x in unusual['rows'][0]['force']]
    assert a.submit(unusual)['rows'][0]['alert'] is True
    assert b.predict('pressfit', unusual['rows'], unusual['context'])['mode'] == 'needs_normal_reference'
    assert a.status()['counts']['baselines'] == 1
    changed = {**unusual['context'],'program':'v2'}
    assert a.predict('pressfit', unusual['rows'], changed)['mode'] == 'needs_normal_reference'


def test_latest_inspection_overrides_previous_pass(installed):
    a,_ = installed
    for i in range(40):
        a.submit(payload(i)); a.feedback(str(i),'pass','inspector','ref')
    a.feedback('0','fail','inspector','reinspection')
    with pytest.raises(ValueError, match='40'):
        a.calibrate(payload()['context'])


def test_manifest_or_route_tampering_fails_closed(installed):
    a,_ = installed
    (a.release/'routes.json').write_text('{"unexpected":{}}')
    with pytest.raises(ValueError, match='registry checksum'):
        PilotEngine(a.state)


def test_service_uses_active_pilot(installed):
    import pandas as pd
    from mlng_ai.service import Service
    a,_ = installed
    result = Service(a.state).predict('pressfit', pd.DataFrame(payload()['rows']), {'context':payload()['context']})
    assert result['release'] == 'test-release'
    assert result['rows'][0]['quality_prediction'] is None


def test_demo_examples_never_calibrate_field_reference(installed):
    a,_ = installed
    for i in range(45):
        p = payload(i); p['demo'] = True
        a.submit(p); a.feedback(str(i),'pass','inspector','ref')
    with pytest.raises(ValueError, match='40'):
        a.calibrate(payload()['context'])


def test_http_auth_input_and_feedback(installed):
    import os
    import socket
    import subprocess
    import sys
    import time
    import urllib.request
    import urllib.error
    a,_ = installed
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0)); port = sock.getsockname()[1]
    proc = subprocess.Popen([sys.executable,'-m','mlng_ai.pilot','serve','--state',str(a.state),'--port',str(port)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/', timeout=.2) as response:
                    assert 'MILG'.encode() in response.read()
                break
            except (OSError, urllib.error.URLError): time.sleep(.1)
        else: pytest.fail('Pilot HTTP server failed to start')
        token = (a.state/'pilot-token.txt').read_text()
        def post(path, body, auth=token):
            req=urllib.request.Request(f'http://127.0.0.1:{port}/api/'+path,
                 data=json.dumps(body).encode(), headers={'Authorization':'Bearer '+auth,'Content-Type':'application/json'})
            with urllib.request.urlopen(req,timeout=10) as response: return json.load(response)
        with pytest.raises(urllib.error.HTTPError) as exc: post('status',{},'bad')
        assert exc.value.code == 401
        assert post('cycle',payload())['mode'] == 'needs_normal_reference'
        assert post('feedback',{'event_id':'0','outcome':'unknown','actor':'operator','evidence':''})['training_performed'] is False
        assert post('status',{})['counts']['events'] == 1
    finally:
        proc.terminate(); proc.communicate(timeout=10)


def test_field_quality_training_promotes_only_inspected_local_model(installed):
    a,b = installed
    with pytest.raises(ValueError, match='100'):
        a.train_field('pressfit',payload()['context'])
    for i in range(200):
        p = payload(i); p['lot_id']='Q'+str(i//20)
        failed = i%20 >= 10
        if failed:
            p['rows'][0]['force'] = [v*10 for v in p['rows'][0]['force']]
        a.submit(p); a.feedback(str(i),'fail' if failed else 'pass','inspector','independent-'+str(i))
    report = a.train_field('pressfit',payload()['context'])
    assert report['installed'] is True
    train,val,test = map(set,report['split_lots'])
    assert not train & val and not train & test and not val & test
    result = a.predict('pressfit',payload()['rows'],payload()['context'])
    assert result['mode'] == 'tenant_quality_candidate'
    assert b.predict('pressfit',payload()['rows'],payload()['context'])['mode'] == 'needs_normal_reference'
    with pytest.raises(ValueError, match='fresh chronological'):
        a.train_field('pressfit',payload()['context'])
    for i in range(200,240):
        p=payload(i);p['lot_id']='Q'+str(i//20)
        failed=i%20>=10
        if failed:p['rows'][0]['force']=[v*10 for v in p['rows'][0]['force']]
        a.submit(p);a.feedback(str(i),'fail' if failed else 'pass','inspector','new-inspection-'+str(i))
    repeated = a.train_field('pressfit',payload()['context'])
    assert repeated['installed'] is True
    assert repeated['previous_comparison']['test']['nonregression'] is True
    a.feedback('0','fail','inspector','inspection-correction')
    result = a.predict('pressfit',payload()['rows'],payload()['context'])
    assert result['field_model_status'] == 'invalidated_by_inspection_revision'
    assert result['rows'][0]['alert'] is None


def test_mct_raw_contract_matches_training_summary():
    from mlng_ai.pilot import mct_waveform
    from mlng_ai.stiehl import _stats
    channels = {'force_x':'N','force_y':'N','force_z':'N','torque_spindle':'N*m'}
    row = {'phase':'cutting','units':channels,'signals':{k:list(range(16)) for k in channels}}
    features = mct_waveform(row)
    assert features['force_x_p2p'] == _stats(np.arange(16),'force_x')['force_x_p2p']
    with pytest.raises(ValueError, match='cutting'):
        mct_waveform({**row,'phase':'idle'})


def test_engineering_limits_are_separate_from_normal_model(installed):
    a,_ = installed
    p = payload(); p['rows'][0]['engineering_limits']={'peak_force_N':[10,20]}
    result = a.submit(p)['rows'][0]
    assert result['engineering_checks']['peak_force_N']['within'] is False
    assert result['alert'] is None and result['quality_prediction'] is None
    p['cycle_id']='invalid'; p['rows'][0]['engineering_limits']={'peak_force_N':[20,10]}
    with pytest.raises(ValueError, match='increasing pairs'):
        a.submit(p)


def test_field_gate_rejects_uninformative_features(installed):
    a,_ = installed
    for i in range(100):
        p=payload();p['cycle_id']=str(i);p['lot_id']='G'+str(i//20)
        a.submit(p);a.feedback(str(i),'pass' if i%2 else 'fail','inspector','ref-'+str(i))
    report=a.train_field('pressfit',payload()['context'])
    assert report['installed'] is False
    assert a.status()['counts']['field_models'] == 0

def test_review_is_separate_from_inspection_labels(installed):
    a,b=installed
    a.submit(payload())
    record=a.review('0','investigate','quality-owner','Check actual tool')
    assert record['training_performed'] is False
    assert a.status()['counts']['reviews']==1
    assert a.status()['counts']['feedback']==0
    with pytest.raises(ValueError):b.review('0','hold','quality-owner')
    with pytest.raises(ValueError):a.review('0','pass','quality-owner')


def test_review_history_is_tenant_local_and_bounded(installed):
    a,b=installed;a.submit(payload());a.review('0','hold','operator','Check measured cycle')
    rows=a.history()['reviews'];assert len(rows)==1
    assert rows[0]['event_id']=='0' and rows[0]['lot_id']==payload()['lot_id']
    assert rows[0]['actor']=='operator' and rows[0]['action']=='hold'
    assert 'request' not in rows[0] and 'result' not in rows[0]
    assert b.history()['reviews']==[]
    for value in (0,201,True,'50'):
        with pytest.raises(ValueError,match='integer'):a.history(value)


def test_review_note_becomes_knowledge_draft_only(installed):
    a,b=installed;a.submit(payload())
    before=a.predict('pressfit',payload()['rows'],payload()['context'])
    r=a.review('0','hold','operator','M 설비는 오후에 힘이 원래 높아요')
    assert r['knowledge_draft'] and r['training_performed'] is False
    from mlng_ai.knowledge import PilotKnowledge
    k=PilotKnowledge(a)
    item=k.store.get(r['knowledge_draft'])
    assert item['status']=='draft' and item['source']=='widget' and item['item']['event_id']=='0'
    assert a.predict('pressfit',payload()['rows'],payload()['context'])==before          # 초안은 판정에 영향 없음
    assert 'knowledge_draft' not in a.review('0','hold','operator','')
    assert PilotKnowledge(b).store.list()==[]                                            # 사이트별 분리
    with pytest.raises(ValueError):k.store.decide(item['id'],'approve','quality-owner')   # 대조 전에는 승인 불가
    assert k.handle('/api/knowledge/export',{})['items']==[]


def test_alarm_budget_flags_broken_false_alarm_promise_without_changing_decisions(installed):
    a,b=installed
    for i in range(45):
        a.submit(payload(i)); a.feedback(str(i),'pass','inspector','inspection-'+str(i))
    ref=a.calibrate(payload()['context'])
    bound=ref['alarm_budget']['false_alarm_bound']
    assert 0 < bound <= 1 and ref['alarm_budget']['normals'] == len(ref['calibration_events'])
    assert a.alarm_budget(payload()['context'])['status'] == 'COLLECTING'
    for i in range(100,125):                                   # 같은 조건의 정상 → 예산 안
        a.submit(payload(i)); a.feedback(str(i),'pass','inspector','i'+str(i))
    assert a.alarm_budget(payload()['context'])['status'] in ('OK','WATCH')
    for i in range(200,240):                                   # 조건이 바뀌어 정상인데도 알림이 계속 남
        p=copy.deepcopy(payload(i)); p['rows'][0]['force']=[x*1.6 for x in p['rows'][0]['force']]
        assert a.submit(p)['rows'][0]['alert'] is True
        a.feedback(str(i),'pass','inspector','i'+str(i))
    s=a.alarm_budget(payload()['context'])
    assert s['status']=='EXCEEDED' and s['recalibration_proposal']['requires_approval']
    assert s['recalibration_proposal']['threshold'] > ref['threshold']
    p=copy.deepcopy(payload(300)); p['rows'][0]['force']=[x*1.6 for x in p['rows'][0]['force']]
    r=a.submit(p)
    assert r['alarm_budget']['status']=='EXCEEDED' and r['rows'][0]['alert'] is True     # 판정은 조용히 바뀌지 않음
    assert b.alarm_budget(payload()['context'])['status']=='NO_BASELINE'


def test_weekly_report_counts_field_use_separately_from_demo(installed):
    from datetime import datetime, timedelta, timezone
    a,b=installed
    for i in range(45):
        a.submit(payload(i)); a.feedback(str(i),'pass','inspector','ref'+str(i))
    a.calibrate(payload()['context'])
    for i in range(100,110):
        a.submit(payload(i))
    odd=copy.deepcopy(payload(200)); odd['rows'][0]['force']=[x*1.6 for x in odd['rows'][0]['force']]
    a.submit(odd); a.review('200','investigate','quality','공구 확인'); a.feedback('200','fail','inspector','ins-200')
    demo=copy.deepcopy(payload(300)); demo['demo']=True; a.submit(demo)
    a.feedback('100','pass','inspector','ins-100')
    r=a.weekly_report()
    assert r['field_events']==56 and r['demo_events']==1
    assert r['alerts']==1 and r['alerts_confirmed_defect']==1 and r['defects_without_alert']==0
    assert r['reviews']=={'total':1,'investigate':1,'hold':0,'with_note':1} and r['minutes_to_review_median']>=0
    assert r['inspection']['fail']==1 and r['training_performed'] is False
    assert len(r['alarm_budget'])==1
    future=(datetime.now(timezone.utc)+timedelta(days=30)).isoformat()
    assert a.weekly_report(since=future, until=(datetime.now(timezone.utc)+timedelta(days=31)).isoformat())['field_events']==0
    with pytest.raises(ValueError):a.weekly_report(since='2026-01-01T00:00:00')
    assert b.weekly_report()['field_events']==0
