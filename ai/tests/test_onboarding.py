import base64
import copy
import io
import json
from pathlib import Path

import pytest

from test_delivery import numeric_state
from test_pilot import installed, payload
from mlng_ai.onboarding import Onboarding,read_table,fetch_table
from mlng_ai.pilot import PilotEngine,write_json
from mlng_ai.learning import LearningManager
from mlng_ai.delivery import backup,restore


def records():
    return [{'작업번호':'A1','LOT':'L1','작업시각':'2026-01-01T09:00:00+09:00',
             'force':.002,'검사결과':'OK','검사번호':'Q1'},
            {'작업번호':'A2','LOT':'L1','작업시각':'2026-01-01T09:01:00+09:00',
             'force':.003,'검사결과':'NG','검사번호':'Q2'}]


def config():
    return dict(process='test_numeric',context=dict(machine_id='M',part_number='P',program='v1'),
        columns=dict(cycle_id='작업번호',lot_id='LOT',observed_at='작업시각',outcome='검사결과',evidence='검사번호'),
        features={'force':dict(column='force',source_unit='kN',engine_unit='N')},
        confirmed=True,demo=False,pass_value='OK',fail_value='NG',actor='QA',learning='off',source={'kind':'folder'})


def sample(wizard,rows=None):
    return wizard.inspect(name='sample.json',data=base64.b64encode(json.dumps(rows or records()).encode()).decode())


def saved(wizard):
    s=sample(wizard);trial=wizard.trial(s['sample_id'],config())
    return wizard.save(trial['trial_id'],s['sample_id'],config())


def test_mapping_trial_is_read_only_and_suggests_metadata(numeric_state):
    engine=PilotEngine(numeric_state);wizard=Onboarding(engine);before=engine.status()['counts']
    s=sample(wizard)
    assert s['metadata']['cycle_id']=='작업번호' and s['candidates'][0]['coverage']==1
    trial=wizard.trial(s['sample_id'],config())
    assert trial['events_written']==0 and trial['valid_rows']==2
    assert engine.status()['counts']==before
    items,_=wizard.prepare(config(),records())
    assert items[0][0]['rows'][0]['force']==2
    assert items[1][1]['outcome']=='fail'


def test_save_requires_matching_trial_then_poll_is_idempotent(numeric_state):
    engine=PilotEngine(numeric_state);wizard=Onboarding(engine)
    s=sample(wizard);trial=wizard.trial(s['sample_id'],config());bad=config();bad['context']['program']='v2'
    with pytest.raises(ValueError,match='시험 분석'):wizard.save(trial['trial_id'],s['sample_id'],bad)
    result=wizard.save(trial['trial_id'],s['sample_id'],config())
    assert engine.status()['counts']['events']==0
    write_json(Path(result['inbox'])/'first.ready.json',records())
    assert wizard.poll()[0]['status']=='complete'
    assert wizard.poll()==[]
    assert engine.status()['counts']['events']==2 and engine.status()['counts']['feedback']==2
    assert wizard.ingest(result['profile_id'],records())['rows']==2
    assert engine.status()['counts']['feedback']==2


@pytest.mark.parametrize('problem',['unit','leakage','missing','nan','timestamp','label','duplicate'])
def test_bad_mapping_or_rows_never_partially_write(numeric_state,problem):
    engine=PilotEngine(numeric_state);wizard=Onboarding(engine);cfg=config();rows=records()
    if problem=='unit':cfg['features']['force']['source_unit']='A'
    elif problem=='leakage':cfg['features']['force']['column']='検査' ;cfg['columns']['outcome']='検査'
    elif problem=='missing':rows[1]['force']=''
    elif problem=='nan':rows[1]['force']='NaN'
    elif problem=='timestamp':rows[1]['작업시각']='2026-01-01T09:01:00'
    elif problem=='label':rows[1]['검사결과']='MAYBE'
    else:rows[1]['작업번호']='A1'
    with pytest.raises(ValueError):wizard.prepare(cfg,rows)
    assert engine.status()['counts']['events']==0


def test_saved_connection_rejects_changed_work_and_release(numeric_state):
    engine=PilotEngine(numeric_state);wizard=Onboarding(engine);p=saved(wizard)
    wizard.ingest(p['profile_id'],records())
    changed=records();changed[1]['force']=.1
    with pytest.raises(ValueError,match='기존 기록'):wizard.ingest(p['profile_id'],changed)
    with engine.db() as db:db.execute("UPDATE connections SET release='different'")
    with pytest.raises(ValueError,match='배포 모델 변경'):wizard.ingest(p['profile_id'],records())
    assert engine.status()['counts']['events']==2


def test_timezone_and_inspection_only_revision(numeric_state):
    engine=PilotEngine(numeric_state);wizard=Onboarding(engine);p=saved(wizard)
    wizard.ingest(p['profile_id'],records());changed=records();changed[0]['검사결과']='NG';changed[0]['검사번호']='Q1-r2'
    wizard.ingest(p['profile_id'],changed)
    assert engine.status()['counts']['events']==2 and engine.status()['counts']['feedback']==3
    cfg=config();cfg['time_offset']='+09:00';rows=records();rows[0]['작업시각']='2026-01-01T09:00:00'
    assert wizard.prepare(cfg,rows)[0][0][0]['observed_at']=='2026-01-01T00:00:00+00:00'


def test_pressfit_arrays_support_normal_reference_waiting(installed):
    engine,_=installed;wizard=Onboarding(engine)
    rows=[{'id':'1','lot':'A','time':'2026-01-01T00:00:00Z','힘곡선':[x*.001 for x in payload()['rows'][0]['force']],
           '변위곡선':payload()['rows'][0]['displacement']}]
    s=sample(wizard,rows);c=next(c for c in s['candidates'] if c['process']=='pressfit');assert c['coverage']==1
    cfg=dict(process='pressfit',context=payload()['context'],columns=dict(cycle_id='id',lot_id='lot',observed_at='time'),
             features={'force':dict(column='힘곡선',source_unit='kN',engine_unit='N'),
                       'displacement':dict(column='변위곡선',source_unit='mm',engine_unit='mm')},confirmed=True,demo=True)
    t=wizard.trial(s['sample_id'],cfg)
    assert t['available']['normal_reference_needed'] and t['results'][0]['rows'][0]['quality_prediction'] is None


def test_file_formats_and_reject_formulas_duplicate_headers():
    from openpyxl import Workbook
    text='작업번호,force\nA1,3\n'
    assert read_table('a.csv',text.encode('cp949'))[1][0]['작업번호']=='A1'
    with pytest.raises(ValueError):read_table('a.csv',b'a,a\n1,2')
    wb=Workbook();ws=wb.active;ws.append(['id','force']);ws.append(['A1',3]);out=io.BytesIO();wb.save(out)
    assert read_table('a.xlsx',out.getvalue())[1][0]['force']==3
    ws['B2']='=1+2';out=io.BytesIO();wb.save(out)
    with pytest.raises(ValueError,match='수식'):read_table('a.xlsx',out.getvalue())


def test_http_explicit_approval_and_no_redirect():
    import threading
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path=='/redirect':self.send_response(302);self.send_header('Location','/records');self.end_headers()
            else:self.send_response(200);self.end_headers();self.wfile.write(json.dumps(records()).encode())
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url='http://127.0.0.1:'+str(server.server_port)
    try:
        assert len(fetch_table(url,'json',True)[1])==2
        with pytest.raises(ValueError):fetch_table(url,'json',False)
        with pytest.raises(ValueError):fetch_table(url+'/redirect','json',True)
        with pytest.raises(ValueError):fetch_table(url+'?token=secret','json',True)
    finally:server.shutdown();server.server_close();thread.join()


def test_learning_link_and_restored_connectors_start_paused(numeric_state,tmp_path):
    engine=PilotEngine(numeric_state);wizard=Onboarding(engine);cfg=config();cfg['learning']='quality'
    s=sample(wizard);t=wizard.trial(s['sample_id'],cfg);p=wizard.save(t['trial_id'],s['sample_id'],cfg)
    assert LearningManager(engine).status()['policies'][0]['enabled']
    write_json(Path(p['inbox'])/'pending.ready.json',records())
    b=backup(engine.state,tmp_path/'backup');restored=PilotEngine(restore(b,tmp_path/'restored'))
    profile=Onboarding(restored).profiles()['profiles'][0]
    assert not profile['enabled'] and (Path(profile['inbox'])/'pending.ready.json').exists()
    assert not LearningManager(restored).status()['policies'][0]['enabled']


def test_unit_header_suggestion_mixed_context_and_policy_preservation(numeric_state):
    engine=PilotEngine(numeric_state);wizard=Onboarding(engine)
    rows=records()
    for r in rows:r['force (kN)']=r.pop('force')
    candidate=sample(wizard,rows)['candidates'][0]
    assert candidate['mapping']['force']=='force (kN)' and candidate['source_units']['force']=='kN'
    rows=records();rows[1]['설비번호']='OTHER'
    with pytest.raises(ValueError,match='조건과 다릅니다'):wizard.prepare(config(),rows)
    LearningManager(engine).configure('test_numeric',config()['context'],{'min_rows':200,'max_fpr':.05})
    cfg=config();cfg['learning']='quality';s=sample(wizard);t=wizard.trial(s['sample_id'],cfg)
    wizard.save(t['trial_id'],s['sample_id'],cfg)
    policy=LearningManager(engine).status()['policies'][0]
    assert policy['min_rows']==200 and policy['max_fpr']==.05


def test_old_received_files_do_not_starve_new_deliveries(numeric_state):
    engine=PilotEngine(numeric_state);wizard=Onboarding(engine);p=saved(wizard)
    for i in range(22):
        rows=records();rows[0]['작업번호']='B'+str(i);rows[1]['작업번호']='C'+str(i)
        write_json(Path(p['inbox'])/f'{i:02}.ready.json',rows)
    assert len(wizard.poll())==20
    assert len(wizard.poll())==2
    assert wizard.poll()==[] and engine.status()['counts']['events']==44


def test_wizard_to_automatic_candidate_training_and_restart(installed):
    from datetime import datetime,timedelta,timezone
    engine,other=installed;wizard=Onboarding(engine);rows=[]
    for i in range(100):
        cycle=payload(i);bad=i%20>=10
        rows.append(dict(id=str(i),lot='L'+str(i//20),time=(datetime(2020,1,1,tzinfo=timezone.utc)+timedelta(seconds=i)).isoformat(),
                         force=[v*(10 if bad else 1) for v in cycle['rows'][0]['force']],displacement=cycle['rows'][0]['displacement'],
                         inspection='NG' if bad else 'OK',evidence='SYNTHETIC-Q'+str(i),closed='1' if i%20==19 else '0'))
    cfg=dict(process='pressfit',context=payload()['context'],columns=dict(cycle_id='id',lot_id='lot',observed_at='time',
             outcome='inspection',evidence='evidence',lot_closed='closed'),
             features={'force':dict(column='force',source_unit='N',engine_unit='N'),
                       'displacement':dict(column='displacement',source_unit='mm',engine_unit='mm')},
             confirmed=True,demo=False,pass_value='OK',fail_value='NG',actor='isolated-test',learning='quality',source={'kind':'folder'})
    s=sample(wizard,rows);t=wizard.trial(s['sample_id'],cfg);p=wizard.save(t['trial_id'],s['sample_id'],cfg)
    assert engine.status()['counts']['events']==0
    write_json(Path(p['inbox'])/'fixture.ready.json',rows)
    result=LearningManager(engine).tick()
    assert result['connections'][0]['status']=='complete' and result['policies'][0]['status']=='activated'
    predicted=engine.predict('pressfit',payload()['rows'],payload()['context'])
    assert predicted['field_model_id']
    assert PilotEngine(engine.state).predict('pressfit',payload()['rows'],payload()['context'])['field_model_id']==predicted['field_model_id']
    assert other.status()['counts']['events']==0 and other.status()['counts']['field_models']==0
