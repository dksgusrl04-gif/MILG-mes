"""Confirmed data mapping, read-only trial inference and tenant-local connectors."""
import base64
import csv
import hashlib
import io
import json
import math
import re
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

from .pilot import context_key, now
from .learning import encoded, fingerprint, parse_time

MAX_BYTES=1_200_000
CONTRACT_UNITS={'spot_weld_aisi1010':{'current_ka':'kA','time_cycles':'cycle'}}
ALIASES={
 'cycle_id':['작업ID','작업번호','cycle','cycleid','operationid'],
 'lot_id':['LOT','로트','로트번호','batch','batchid'],
 'observed_at':['작업시각','작업완료시각','timestamp','datetime','recorded_at'],
 'outcome':['검사결과','합불','PassOrFail','inspection_result'],
 'evidence':['검사근거','검사번호','inspection_id'],
 'lot_closed':['LOT종료','lot_complete'],
 'machine_id':['설비ID','설비번호','machine'], 'part_number':['품목번호','품번','part'],
 'program':['프로그램','프로그램버전','program_version'],
 'force':['압입힘','힘곡선','force_curve'], 'displacement':['변위','변위곡선','displacement_curve'],
 'tempering_time_s':['템퍼링시간','temperingtime'], 'tempering_temperature_c':['템퍼링온도','temperingtemperature'],
 'current_ka':['용접전류','weldingcurrent'], 'time_cycles':['용접사이클','weldingcycles'],
}
LEAKAGE={'passorfail','outcome','inspectionresult','검사결과','합불','불량','불량여부','reason','불량원인','prediction','predicted','qualityprediction'}
UNITS={'N':('force',1,0),'kN':('force',1000,0),'mm':('length',1,0),'m':('length',1000,0),
       's':('time',1,0),'ms':('time',.001,0),'min':('time',60,0),
       'A':('current',1,0),'kA':('current',1000,0),'Pa':('pressure',1,0),'kPa':('pressure',1000,0),
       'MPa':('pressure',1e6,0),'bar':('pressure',1e5,0),'PSI':('pressure',6894.757293,0),
       '°C':('temperature',1,0),'K':('temperature',1,-273.15),
       '1':('dimensionless',1,0),'%':('percent',1,0),'wt%':('weight_percent',1,0)}


def norm(value):return re.sub(r'[^\w가-힣]','',str(value).lower()).replace('_','')


def read_table(name, data):
    if len(data)>MAX_BYTES:raise ValueError('샘플/수신 파일은 1.2 MB 이하로 나눠 주세요.')
    suffix=Path(name).suffix.lower()
    if suffix=='.xlsx':
        from openpyxl import load_workbook
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(x.file_size for x in z.infolist())>20_000_000:raise ValueError('Excel 압축 해제 크기 제한 초과')
        workbook=load_workbook(io.BytesIO(data),read_only=True,data_only=False)
        try:
            if len(workbook.worksheets)!=1:raise ValueError('분석할 시트 하나만 포함한 XLSX로 저장해 주세요.')
            sheet=workbook.worksheets[0]
            if sheet.max_column>128 or sheet.max_row>10001:raise ValueError('최대 128열·10000행입니다.')
            values=[]
            for row in sheet.iter_rows():
                if any(c.data_type=='f' for c in row):raise ValueError('수식이 아닌 측정 결과 값으로 저장해 주세요.')
                values.append([c.value.isoformat() if isinstance(c.value,datetime) else c.value for c in row])
        finally:workbook.close()
        if not values:raise ValueError('빈 파일입니다.')
        headers=[str(v).strip() if v is not None else '' for v in values[0]]
        records=[dict(zip(headers,row)) for row in values[1:] if any(v is not None for v in row)]
    elif suffix in ('.csv','.tsv'):
        try:text=data.decode('utf-8-sig')
        except UnicodeDecodeError:text=data.decode('cp949')
        try:dialect=csv.Sniffer().sniff(text[:8192],delimiters=',;\t')
        except csv.Error:dialect=csv.excel_tab if suffix=='.tsv' else csv.excel
        reader=csv.DictReader(io.StringIO(text),dialect=dialect)
        headers=reader.fieldnames or []
        records=[]
        for row in reader:
            if None in row or any(v is None for v in row.values()):raise ValueError('CSV 행의 열 개수가 일치하지 않습니다.')
            records.append(row)
    elif suffix=='.json':
        value=json.loads(data.decode('utf-8-sig'))
        records=value.get('records') if isinstance(value,dict) else value
        if not isinstance(records,list) or not records or not all(isinstance(r,dict) for r in records):
            raise ValueError('JSON은 작업별 객체 배열 또는 {records:[...]} 형식이어야 합니다.')
        headers=list(records[0])
        if any(set(r)!=set(headers) for r in records):raise ValueError('JSON 행마다 동일한 칼럼이 필요합니다.')
    else:raise ValueError('CSV, TSV, XLSX, JSON을 지원합니다.')
    if not headers or len(headers)>128 or len(set(headers))!=len(headers) or any(not h or len(h)>200 for h in headers):
        raise ValueError('중복 없는 칼럼명(최대 128개)이 필요합니다.')
    if not 1<=len(records)<=10000:raise ValueError('작업 데이터 1~10000행이 필요합니다.')
    encoded(records)  # rejects non-finite JSON numbers
    return headers,records


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ValueError('주소 리디렉션을 허용하지 않습니다. 최종 데이터 주소를 입력하세요.')


def validate_address(url, format, approved):
    if approved is not True:raise ValueError('주소 접속 확인이 필요합니다.')
    parts=urlsplit(url)
    if parts.scheme not in ('http','https') or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ValueError('인증정보 없는 HTTP/HTTPS 데이터 주소만 사용하세요.')
    if re.search(r'(token|password|secret|api.?key)=',parts.query,re.I):raise ValueError('URL에 비밀키를 넣지 마세요. 파일 수신 또는 Push API를 사용하세요.')
    if format not in ('csv','tsv','json','xlsx'):raise ValueError('응답 형식을 지정하세요.')


def fetch_table(url, format, approved):
    validate_address(url,format,approved)
    with build_opener(NoRedirect()).open(Request(url,headers={'Accept':'application/json,text/csv,*/*'}),timeout=10) as response:
        data=response.read(MAX_BYTES+1)
    return read_table('source.'+format,data)


class Onboarding:
    def __init__(self, engine):
        self.engine=engine
        with engine.db() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS connection_samples(id TEXT PRIMARY KEY,created TEXT,records TEXT);
              CREATE TABLE IF NOT EXISTS connection_trials(id TEXT PRIMARY KEY,created TEXT,sample TEXT,config TEXT,release TEXT);
              CREATE TABLE IF NOT EXISTS connections(id TEXT PRIMARY KEY,created TEXT,config TEXT,release TEXT,enabled INTEGER,last_poll REAL,result TEXT);
              CREATE TABLE IF NOT EXISTS connection_receipts(profile TEXT,hash TEXT,result TEXT,PRIMARY KEY(profile,hash));''')

    def catalog(self):
        result=[]
        for process,cap in self.engine.manifest['processes'].items():
            sample=self.engine.example(process)['rows'][0]
            supported=all(k=='units' or isinstance(v,(str,int,float,list)) for k,v in sample.items())
            fields=[]
            for key,value in sample.items():
                if key=='units':continue
                unit=sample.get('units',{}).get(key,cap.get('input_units',{}).get(key,CONTRACT_UNITS.get(process,{}).get(key,'UNCONFIRMED')))
                fields.append(dict(name=key,type='array' if isinstance(value,list) else 'number' if isinstance(value,(int,float)) else 'string',unit=unit or '1'))
            result.append(dict(process=process,target=cap.get('target',''),supported=supported,fields=fields,
                reason='' if supported else '전용 중첩 레코드 형식: 기존 공정 API 어댑터 연결 필요'))
        return result

    def inspect(self,name=None,data=None,url=None,format='json',approved=False):
        if url:headers,records=fetch_table(url,format,approved)
        else:
            try:raw=base64.b64decode(data,validate=True)
            except Exception as exc:raise ValueError('파일 업로드 형식 오류') from exc
            headers,records=read_table(name,raw)
        identity=uuid.uuid4().hex
        with self.engine.db() as db:
            db.execute('INSERT INTO connection_samples VALUES(?,?,?)',(identity,now(),encoded(records)))
            # Bound retained samples; saved connectors do not depend on raw preview files.
            db.execute('DELETE FROM connection_samples WHERE id NOT IN (SELECT id FROM connection_samples ORDER BY created DESC LIMIT 20)')
        def suggest(key):
            names={norm(key),*(norm(a) for a in ALIASES.get(key,[]))}
            found=[c for c in headers if norm(c) in names or norm(re.sub(r'\s*[\[(][^\])]+[\])]\s*$','',c)) in names]
            return found[0] if len(found)==1 else ''
        candidates=[]
        for contract in self.catalog():
            mappings={f['name']:suggest(f['name']) for f in contract['fields']}
            matched=sum(bool(v) for v in mappings.values())
            unit_suggestions={}
            for key,column in mappings.items():
                match=re.search(r'[\[(]([^\])]+)[\])]\s*$',column)
                if match and match[1] in UNITS:unit_suggestions[key]=match[1]
            candidates.append({**contract,'matches':matched,'coverage':matched/max(1,len(mappings)),
                               'mapping':mappings,'source_units':unit_suggestions})
        candidates.sort(key=lambda c:(c['supported'],c['coverage'],c['matches']),reverse=True)
        return dict(sample_id=identity,columns=headers,rows=len(records),preview=records[:3],candidates=candidates,
                    metadata={k:suggest(k) for k in ('cycle_id','lot_id','observed_at','outcome','evidence','lot_closed')})

    def sample(self,identity):
        with self.engine.db() as db:row=db.execute('SELECT records FROM connection_samples WHERE id=?',(identity,)).fetchone()
        if not row:raise ValueError('샘플이 만료되었습니다. 다시 등록하세요.')
        return json.loads(row[0])

    def validate_config(self,cfg):
        context_key(cfg.get('context'))
        contract=next((c for c in self.catalog() if c['process']==cfg.get('process')),None)
        if not contract or not contract['supported']:raise ValueError('마법사에서 연결 가능한 공정을 선택하세요.')
        if cfg.get('confirmed') is not True:raise ValueError('작업 구간·특징 의미·단위 확인이 필요합니다.')
        if type(cfg.get('demo')) is not bool:raise ValueError('실제 데이터/시연 데이터 구분이 필요합니다.')
        fields=cfg.get('features',{})
        if set(fields)!=set(f['name'] for f in contract['fields']):raise ValueError('필수 센서 항목의 매핑이 누락되었습니다.')
        columns=cfg.get('columns',{})
        if any(not columns.get(k) for k in ('cycle_id','lot_id','observed_at')):raise ValueError('작업 ID·LOT·작업 시각을 연결하세요.')
        inspection_columns={columns.get(k) for k in ('outcome','evidence','lot_closed') if columns.get(k)}
        used=[]
        for field in contract['fields']:
            spec=fields[field['name']];source=spec.get('column')
            if not source:raise ValueError('센서 칼럼 누락: '+field['name'])
            if source in inspection_columns or norm(source) in LEAKAGE:raise ValueError('검사 결과·예측값은 센서 입력에 사용할 수 없습니다: '+source)
            if source in used:raise ValueError('하나의 칼럼을 서로 다른 센서 항목에 중복 연결할 수 없습니다.')
            used.append(source)
            if field['type']!='string':self.conversion(field['unit'],spec)
        if columns.get('outcome'):
            if not columns.get('evidence'):raise ValueError('검사 결과에는 독립 검사 근거 칼럼이 필요합니다.')
            values=[str(cfg.get(k,'')) for k in ('pass_value','fail_value')]
            if any(not v.strip() for v in values) or values[0]==values[1]:raise ValueError('합격·불합격 값을 서로 다르게 지정하세요.')
            if not isinstance(cfg.get('actor'),str) or not cfg['actor'].strip() or len(cfg['actor'])>100:raise ValueError('검사 담당자/시스템 이름은 1~100자여야 합니다.')
        mode=cfg.get('learning','off')
        if mode not in ('off','quality','normal_reference'):raise ValueError('학습 방식 오류')
        if mode!='off' and (cfg['demo'] or not columns.get('outcome')):raise ValueError('자동 학습은 실제 데이터와 독립 검사 매핑이 필요합니다.')
        if mode=='normal_reference' and cfg['process']!='pressfit':raise ValueError('정상 기준 자동 생성은 압입 공정에서 지원합니다.')
        source=cfg.get('source',{'kind':'folder'})
        if source.get('kind') not in ('folder','http'):raise ValueError('수신 방식 오류')
        if source['kind']=='http':
            # Parse locally at save; network request is explicit at sample inspection/poll.
            validate_address(source.get('url',''),source.get('format'),source.get('approved'))
        offset=cfg.get('time_offset','')
        if offset and not re.fullmatch(r'[+-](?:0\d|1[0-4]):[0-5]\d',offset):raise ValueError('시간대는 +09:00 같은 형식으로 지정하세요.')
        return contract

    @staticmethod
    def conversion(target,spec):
        source=spec.get('source_unit','').strip();dest=spec.get('engine_unit','').strip()
        if not source or not dest or source=='UNCONFIRMED' or dest=='UNCONFIRMED':raise ValueError('측정 단위를 확인하세요.')
        if target in ('UNCONFIRMED','source_sensor_unit'):
            if spec.get('source_reference_confirmed') is not True or source!=dest:
                raise ValueError('원본 센서 단위 모델은 학습 데이터의 센서 정의·스케일 일치를 별도로 확인해야 합니다.')
            return 1.,0.
        if dest!=target:raise ValueError('모델 입력 단위는 '+target+'입니다.')
        if source==dest:return 1.,0.
        if source not in UNITS or dest not in UNITS or UNITS[source][0]!=UNITS[dest][0]:
            raise ValueError('지원하지 않는 단위 변환: '+source+' → '+dest)
        _,s,offset=UNITS[source];_,d,doffset=UNITS[dest]
        return s/d,(offset-doffset)/d

    def prepare(self,cfg,records):
        contract=self.validate_config(cfg);columns=cfg['columns'];items=[];seen=set();last=None
        for index,row in enumerate(records,1):
            try:
                for key in ('machine_id','part_number','program'):
                    aliases={norm(key),*(norm(a) for a in ALIASES[key])}
                    for column in row:
                        if norm(column) in aliases and str(row[column]).strip()!=cfg['context'][key]:
                            raise ValueError('원본 '+column+' 값이 지정한 조건과 다릅니다. 설비·품목·프로그램별로 연결을 분리하세요.')
                def cell(key):
                    value=row.get(columns.get(key,''))
                    return '' if value is None else str(value).strip()
                cycle,lot=cell('cycle_id'),cell('lot_id')
                if not cycle or not lot or cycle in seen:raise ValueError('작업 ID·LOT 누락 또는 작업 ID 중복')
                seen.add(cycle);observed=cell('observed_at')
                raw_time=datetime.fromisoformat(observed.replace('Z','+00:00'))
                if raw_time.utcoffset() is None and cfg.get('time_offset'):observed+=cfg['time_offset']
                when=parse_time(observed)
                if last and when<last:raise ValueError('작업 시각순으로 정렬해 주세요.')
                last=when;inputs={}
                for field in contract['fields']:
                    spec=cfg['features'][field['name']];value=row.get(spec['column'])
                    if value is None or value=='':raise ValueError('센서값 누락: '+spec['column'])
                    if field['type']=='string':inputs[field['name']]=str(value)
                    else:
                        scale,offset=self.conversion(field['unit'],spec)
                        if field['type']=='array':
                            value=json.loads(value) if isinstance(value,str) else value
                            if not isinstance(value,list) or not 8<=len(value)<=100000:raise ValueError('파형은 정렬된 숫자 배열(8~100000점)이 필요합니다.')
                            converted=[float(x)*scale+offset for x in value]
                            if any(isinstance(x,bool) for x in value) or not all(math.isfinite(x) for x in converted):raise ValueError('유효하지 않은 파형 값')
                        else:
                            if isinstance(value,bool):raise ValueError('센서값에 불리언을 사용할 수 없습니다.')
                            converted=float(value)*scale+offset
                            if not math.isfinite(converted):raise ValueError('센서값이 유한한 숫자가 아닙니다.')
                        inputs[field['name']]=converted
                if cfg['process']=='pressfit':inputs['units']={'force':'N','displacement':'mm'}
                event=fingerprint([cfg['process'],cfg['context'],cycle])
                payload=dict(process=cfg['process'],cycle_id=event,lot_id=lot,observed_at=when.isoformat(),
                             context=cfg['context'],demo=cfg['demo'],rows=[inputs],source_cycle_id=cycle)
                feedback=None
                if columns.get('outcome') and cell('outcome'):
                    label=cell('outcome')
                    if label not in (str(cfg['pass_value']),str(cfg['fail_value'])):raise ValueError('미등록 검사 결과 값: '+label)
                    if not cell('evidence') or len(cell('evidence'))>1000:raise ValueError('독립 검사 근거는 1~1000자여야 합니다.')
                    feedback=dict(event_id=event,outcome='pass' if label==str(cfg['pass_value']) else 'fail',
                                  actor=cfg['actor'],evidence=cell('evidence'))
                    feedback['source_id']='mapping-'+fingerprint(feedback)
                closed=cell('lot_closed')
                if closed and closed not in ('true','false','1','0'):raise ValueError('LOT 종료는 true/false 또는 1/0으로 지정하세요.')
                items.append((payload,feedback,closed in ('true','1')))
            except (ValueError,TypeError,KeyError) as exc:raise ValueError(f'{index}행: {exc}') from exc
        # All rows must pass inference and existing-ID checks before any commit.
        results=[]
        for payload,feedback,closed in items:
            result=self.engine.predict(cfg['process'],payload['rows'],cfg['context'])
            if not result.get('rows') or any(r.get('input_valid') is False for r in result['rows']):raise ValueError('모델 입력 계약에 맞지 않는 값이 있습니다.')
            with self.engine.db() as db:
                existing=db.execute('SELECT request_hash FROM events WHERE id=?',(payload['cycle_id'],)).fetchone()
                closed_lot=db.execute('SELECT 1 FROM learning_lots WHERE scope=? AND process=? AND lot=?',
                                     (context_key(cfg['context']),cfg['process'],payload['lot_id'])).fetchone()
            digest=hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False,allow_nan=False).encode()).hexdigest()
            if existing and existing[0]!=digest:raise ValueError('동일 작업 ID의 입력이 기존 기록과 다릅니다.')
            if closed_lot and not existing:raise ValueError('이미 종료한 LOT에는 새 작업을 추가할 수 없습니다.')
            if len(results)<10:results.append(dict(cycle_id=payload['source_cycle_id'],**result))
        return items,results

    def trial(self,sample_id,config):
        records=self.sample(sample_id)
        items,results=self.prepare(config,records)
        identity=uuid.uuid4().hex
        with self.engine.db() as db:db.execute('INSERT INTO connection_trials VALUES(?,?,?,?,?)',
            (identity,now(),sample_id,fingerprint(config),self.engine.release_sha256))
        outcomes=[f['outcome'] for _,f,_ in items if f]
        return dict(trial_id=identity,valid_rows=len(items),results=results,events_written=0,
                    inspections=dict(pass_count=outcomes.count('pass'),fail_count=outcomes.count('fail')),
                    available=dict(inference=True,inspection_link=bool(config['columns'].get('outcome')),
                      normal_reference_needed=any(r.get('mode')=='needs_normal_reference' for r in results)),
                    note='입력 연결 시험입니다. 현장 예측 정확도 검증은 독립 시험 구간으로 진행합니다.')

    def save(self,trial_id,sample_id,config):
        self.validate_config(config)
        with self.engine.db() as db:trial=db.execute('SELECT created,sample,config,release FROM connection_trials WHERE id=?',(trial_id,)).fetchone()
        if not trial or trial[1]!=sample_id or trial[2]!=fingerprint(config) or trial[3]!=self.engine.release_sha256 or time.time()-parse_time(trial[0]).timestamp()>86400:
            raise ValueError('설정이 변경되었거나 시험 결과가 만료되었습니다. 시험 분석을 다시 실행하세요.')
        self.prepare(config,self.sample(sample_id))
        identity=uuid.uuid4().hex;folder=self.engine.state/'connections'/identity/'inbox';folder.mkdir(parents=True)
        with self.engine.db() as db:
            db.execute('INSERT INTO connections VALUES(?,?,?,?,?,?,?)',(identity,now(),encoded(config),self.engine.release_sha256,1,0,'{}'))
            if config.get('learning','off')!='off':
                from .learning import DEFAULTS
                existing=db.execute('SELECT config FROM learning_policies WHERE scope=? AND process=?',
                                    (context_key(config['context']),config['process'])).fetchone()
                policy={**DEFAULTS,**(json.loads(existing[0]) if existing else {}),
                        'enabled':True,'mode':config['learning']}
                db.execute('INSERT OR REPLACE INTO learning_policies VALUES(?,?,?,?)',
                           (context_key(config['context']),config['process'],encoded(policy),now()))
            from .learning import LearningManager
            LearningManager(self.engine).audit(db,context_key(config['context']),config['process'],'connection_saved',
                dict(profile_id=identity,learning=config.get('learning','off')))
        return dict(profile_id=identity,inbox=str(folder),push_endpoint='/api/onboarding/ingest',sample_imported=False)

    def profiles(self):
        with self.engine.db() as db:rows=db.execute('SELECT id,config,enabled,result,release FROM connections ORDER BY created DESC').fetchall()
        return dict(profiles=[dict(profile_id=i,config=json.loads(c),enabled=bool(e),last_result=json.loads(r),
                            requires_revalidation=v!=self.engine.release_sha256,inbox=str(self.engine.state/'connections'/i/'inbox')) for i,c,e,r,v in rows])

    def enable(self,profile_id,enabled):
        if type(enabled) is not bool:raise ValueError('enabled는 불리언이어야 합니다.')
        with self.engine.db() as db:
            row=db.execute('SELECT release FROM connections WHERE id=?',(profile_id,)).fetchone()
            if not row:raise ValueError('등록되지 않은 연결입니다.')
            if enabled and row[0]!=self.engine.release_sha256:raise ValueError('모델 배포가 변경되었습니다. 새 연결 시험이 필요합니다.')
            db.execute('UPDATE connections SET enabled=? WHERE id=?',(int(enabled),profile_id))
        return dict(profile_id=profile_id,enabled=enabled)

    def ingest(self,profile_id,records):
        if not isinstance(records,list) or not 1<=len(records)<=10000 or not all(isinstance(r,dict) for r in records):raise ValueError('작업 객체 배열이 필요합니다.')
        with self.engine.db() as db:row=db.execute('SELECT config,release,enabled FROM connections WHERE id=?',(profile_id,)).fetchone()
        if not row or not row[2]:raise ValueError('활성화된 연결이 아닙니다.')
        if row[1]!=self.engine.release_sha256:raise ValueError('배포 모델 변경: 연결 설정을 다시 검증하세요.')
        cfg=json.loads(row[0]);items,_=self.prepare(cfg,records)
        from .learning import LearningManager
        for payload,feedback,_ in items:
            self.engine.submit(payload)
            if feedback:self.engine.feedback(**feedback)
        for lot in {p['lot_id'] for p,_,closed in items if closed}:
            if not cfg['demo']:LearningManager(self.engine).close_lot(cfg['process'],cfg['context'],lot,cfg.get('actor') or 'connector')
        result=dict(status='complete',rows=len(items),inspection_rows=sum(f is not None for _,f,_ in items),updated=now())
        with self.engine.db() as db:db.execute('UPDATE connections SET result=? WHERE id=?',(encoded(result),profile_id))
        return result

    def poll(self):
        outcomes=[]
        for profile in self.profiles()['profiles']:
            if not profile['enabled']:continue
            identity=profile['profile_id'];cfg=profile['config'];source=cfg.get('source',{'kind':'folder'})
            try:
                if profile['requires_revalidation']:raise ValueError('배포 모델 변경: 연결 설정 재검증 필요')
                incoming=[]
                if source['kind']=='http':
                    with self.engine.db() as db:last=db.execute('SELECT last_poll FROM connections WHERE id=?',(identity,)).fetchone()[0]
                    if time.time()-last<60:continue
                    with self.engine.db() as db:db.execute('UPDATE connections SET last_poll=? WHERE id=?',(time.time(),identity))
                    _,records=fetch_table(source['url'],source['format'],source['approved'])
                    incoming.append(('HTTP',records))
                else:
                    folder=self.engine.state/'connections'/identity/'inbox'
                    for path in sorted(folder.glob('*.ready.*')):
                        if path.suffix.lower() not in ('.csv','.tsv','.xlsx','.json') or path.is_symlink():continue
                        if path.stat().st_size>MAX_BYTES:raise ValueError('파일 크기 제한 초과: '+path.name)
                        _,records=read_table(path.name,path.read_bytes())
                        with self.engine.db() as db:
                            done=db.execute('SELECT 1 FROM connection_receipts WHERE profile=? AND hash=?',(identity,fingerprint(records))).fetchone()
                        if done:continue
                        incoming.append((path.name,records))
                        if len(incoming)>=20:break
                for name,records in incoming:
                    digest=fingerprint(records)
                    with self.engine.db() as db:done=db.execute('SELECT 1 FROM connection_receipts WHERE profile=? AND hash=?',(identity,digest)).fetchone()
                    if done:continue
                    result=self.ingest(identity,records)
                    with self.engine.db() as db:db.execute('INSERT OR REPLACE INTO connection_receipts VALUES(?,?,?)',(identity,digest,encoded(result)))
                    outcomes.append(dict(profile_id=identity,file=name,**result))
            except Exception as exc:
                result=dict(status='error',reason=str(exc),updated=now());outcomes.append(dict(profile_id=identity,**result))
                with self.engine.db() as db:db.execute('UPDATE connections SET result=? WHERE id=?',(encoded(result),identity))
        return outcomes
