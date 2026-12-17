'use strict';
const $=id=>document.getElementById(id), show=(id,v)=>$(id).hidden=!v;
const label={smcAC:'주축 AC',smcDC:'주축 DC',vib_table:'테이블 진동',vib_spindle:'주축 진동',AE_table:'테이블 AE',AE_spindle:'주축 AE'};
const keys=Object.keys(label), widget=document.querySelector('milg-ai-widget');
const token=document.querySelector('meta[name=lab]').content;
widget.configure({endpoint:location.origin,token,actor:'실험 담당자',featureLabels:label,notes:true});
widget.$('#noteBox').firstChild.textContent='모의 점검 메모 · 저장 파일에 포함됩니다';
let shown;
widget.addEventListener('milg:result',e=>{shown={id:e.detail.event_id,at:Date.now()}});
const prices=document.querySelector('meta[name=price]').content.split(',').map(Number);
const spec={
 shift:['교대 길이 (분)',480,60,1440],jobs:['생산 작업 수',72,12,96],seed:['난수 시드',42,0,999999],interval:['기존 교체 주기 (회)',12,2,40],maximum:['MILG 사용 상한 (회)',12,2,48],
 toolCost:['공구 1개 (원)',50000],stopCost:['설비 정지 1분 (원)',1500],labor:['점검 인력 시급 (원)',30000],loss:['마모 초과 작업당 추가 손실 (원)',0],
 batches:['월 동일 생산 묶음 수',22,1,1000],internal:['고객 자체 초기 비용 (원)',0],setup:['초기 연동비 (원)',prices[0]],annual:['연간 라이선스 (원)',prices[1]],supply:['파트너 연간 공급가 (원)',prices[2]]};
const planFields={company:'협력사 별칭',machine:'설비 · 품목 · 프로그램',owner:'현장 담당자',buyer:'구매 결정권자',period:'검증 시작일 · 종료일',baseline:'기존 교체 기준',accept:'허용 오경보 및 미검출 기준',target:'조사 시간 절감 목표',decision:'유료 전환 조건',stage:'진행 단계 및 증빙',hours:'연동 인시',rate:'인시당 원가 (원)',travel:'초기 출장비 (원)',support:'연간 서버·유지·지원비 (원)',sales:'직접 영업비 (원)',partner:'파트너 공급 연간 직접비 (원)'};
const numeric=Object.keys(planFields).slice(10);
const fmt=n=>Number(n).toLocaleString('ko-KR',{maximumFractionDigits:2}), won=n=>fmt(Math.round(n))+'원';
const percent=(a,b)=>b?(100*a/b).toFixed(1)+'%':'산출 불가';
const esc=v=>String(v).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const action={replace:'담당자 교체',defer:'담당자 연기',check:'추가 점검',change:'확인 후 교체',limit:'상한 교체',continue:'계속 가공'};
const desc={standard:'일정한 마모 속도',wear:'마모 속도 1.9배',drift:'주축 DC 측정값 55% 증가',offline:'주축 진동 4건 누락',csv:'사용자 CSV · 독립 검사값이 있는 행만 평가',nasa:'NASA 공개 가공 기록 · 학습에 쓰인 자료 포함'};
let cfg=Object.fromEntries(Object.entries(spec).map(([k,v])=>[k,v[1]])), data,pos=0,timer,sourceCsv='',reviews=[],busy=false;
function setup(){
 $('fields').innerHTML=Object.entries(spec).map(([k,[title,v,min=0,max=1000000000]])=>'<label>'+title+'<input required type="number" min="'+min+'" max="'+max+'" id="f_'+k+'" value="'+cfg[k]+'"></label>').join('');
}

function plan(){
 let saved={};
 try{saved=JSON.parse(localStorage.getItem('milg-factory-plan')||'{}')}catch{}
 $('plan').innerHTML=Object.entries(planFields).map(([k,title])=>'<label>'+title+'<input maxlength="160" '+(numeric.includes(k)?'type="number" min="0" max="1000000000"':'')+' id="p_'+k+'"></label>').join('');
 for(const k of Object.keys(planFields)) $('p_'+k).value=saved[k]??'';
 $('plan').oninput=()=>{$('saved').textContent='';margins()};
}
function getPlan(){return Object.fromEntries(Object.keys(planFields).map(k=>[k,$('p_'+k).value.trim()]))}
function line(k,v){return '<div class="row"><span>'+k+'</span><strong>'+v+'</strong></div>'}
function margins(){
 const p=getPlan(), valid=ks=>ks.every(k=>p[k]!==''&&$('p_'+k).checkValidity());
 const direct=valid(numeric.slice(0,5)), cost=p.hours*p.rate+Number(p.travel)+Number(p.support)+Number(p.sales);
 $('margin').innerHTML=line('첫해 직접 판매가',won(cfg.annual+cfg.setup))+line('첫해 공헌이익',direct?won(cfg.annual+cfg.setup-cost):'비용 입력 필요')+line('파트너 연간 공급가',won(cfg.supply))+line('파트너 연간 공헌이익',valid(['partner'])?won(cfg.supply-p.partner):'직접비 입력 필요')+'<p>직접 판매는 연동 인건비, 출장비, 지원비, 영업비를 뺍니다. 파트너 공급은 파트너 전용 직접비만 차감합니다. 고정비·세금 제외.</p>';
}
function error(msg=''){show('notice',!!msg);$('notice').textContent=msg}
function stop(){clearInterval(timer);timer=null;$('play').textContent='▶ 재생';$('cell').classList.remove('playing')}
function hideWidget(){widget.hidden=true;widget.sequence++;widget.controller?.abort();widget.clear();widget.$('#note').value=''}
function tab(id){
 stop();hideWidget();
 if(id==='compare')compare();
 for(const t of ['monitor','compare','poc'])show(t,t===id);
 document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('on',b.dataset.tab===id));
}
async function run(mode, csv='', nextCfg=cfg){
 if(busy)return;
 busy=true;stop();hideWidget();error();show('loading',true);show('workspace',false);
 const {jobs,seed,interval,maximum}=nextCfg;
 try{
  const response=await fetch('/api/run',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:JSON.stringify({config:{jobs,seed,interval,maximum,mode},csv})});
  const result=await response.json();if(!response.ok)throw Error(result.error);
  data=result;cfg=nextCfg;sourceCsv=csv;reviews=[];pos=0;
  $('seek').max=data.rows.length-1;$('mode').value=mode;
  $('source').textContent=(data.simulated?'모의 생산':mode==='nasa'?'공개 기록 재생':'사용자 기록 재생')+'  /  MCT-01  ·  운영 DB 분리';
  $('scenario').textContent=desc[mode]+(data.simulated?'  ·  '+(mode==='standard'?'전 구간':(Math.floor(jobs/3)+1)+'회부터')+'  ·  시드 '+seed+'  ·  기존 '+interval+'회 / MILG 상한 '+maximum+'회':'');
  $('version').textContent='모델 '+data.model_sha256.slice(0,8);
  $('threshold').textContent='경보 기준 > '+data.threshold.toFixed(4);
  draw();compare();margins();tab('monitor');
 }catch(e){error(e.message);if(data)$('mode').value=data.source}
 finally{busy=false;show('workspace',!!data);show('loading',false)}
}
function chart(){
 const start=Math.max(0,pos-35), slice=data.rows.slice(start,pos+1), points=[];
 const y=v=>(96-v*86).toFixed(2), x=i=>12+i*476/Math.max(11,slice.length-1);
 let last=false;
 slice.forEach((r,i)=>{
  if(r.score==null){last=false;return}
  points.push((last?'L':'M')+x(i)+' '+y(r.score));last=true;
 });
 $('trend').innerHTML=[10,53,96].map(h=>'<path d="M10 '+h+' H490" stroke="#e4ebf4"/>').join('')+
 '<path d="M10 '+y(data.threshold)+' H490" stroke="#d17c26" stroke-dasharray="5 4"/><path d="'+points.join(' ')+'" stroke="#435bdd" stroke-width="2.5" fill="none"/>'+
 slice.map((r,i)=>r.score==null?'<path d="M'+x(i)+' 10v86" stroke="#8895aa" stroke-dasharray="3 3"/>':'<circle cx="'+x(i)+'" cy="'+y(r.score)+'" r="'+(i===slice.length-1?5:3)+'" fill="'+(r.alert?'#eb7235':'#435bdd')+'"/>').join('');
}
function status(r){return r.alert===null?'판단 불가':r.alert?'경보':'기준 이내'}
function draw(){
 const r=data.rows[pos], none=r.alert===null;
 $('index').textContent=(pos+1)+' / '+data.rows.length;$('seek').value=pos;
 $('lot').textContent=r.lot;$('ref').textContent=r.ref;$('minute').textContent=fmt(r.minute)+'분'+(data.source==='nasa'?' · 공구별':' · 누적');
 $('tool').textContent=r.tool.slice(0,6);$('state').textContent=status(r);$('state').className='badge '+(none?'gray':r.alert?'warn':'');
 $('lamp').setAttribute('fill',none?'#8691a4':r.alert?'#f67c2c':'#12ba96');
 $('score').textContent=none?'—':r.score.toFixed(4);
 $('sensors').innerHTML=keys.map(k=>'<div>'+label[k]+'<b>'+(r.sensors[k]==null?'누락':r.sensors[k].toFixed(3))+'</b></div>').join('');
 const top=r.top.filter(t=>t.score>0).sort((a,b)=>b.score-a.score)[0];
 $('reason').textContent=none?'센서 입력을 확인하세요':r.alert?'마모 측정 요청'+(top?' · 점수 상승 기여  '+label[top.feature]:''):'기존 점검 기준을 유지하세요';
 $('advice').textContent=(none?'누락 신호를 복구하고 현장 기준에 따라 점검하세요.':r.alert?'실측 마모와 가공 조건을 대조해 교체 여부를 결정하세요.':'분류 점수는 불량 확률이 아닙니다.')+(r.action?'  모의 조치 · '+action[r.action]:'');
 const check=r.watch?.dc_shift?'최근 5건 중 3건 이상에서 AC 대비 DC 전류가 높습니다. 가공 조건과 센서 영점을 확인하세요.':r.watch?.flat_channels?.length?'동일 신호가 네 번 이상 반복됩니다. 센서 연결을 확인하세요.':'';
 show('signalCheck',!!check);$('signalCheck').textContent=check;
 $('widget').disabled=none;$('step').disabled=pos===data.rows.length-1;
 $('next').disabled=!data.rows.some((x,i)=>i>pos&&attention(x,i));chart();
 const last=reviews.filter(v=>v.event_id===r.event).at(-1);
 show('decision',!!last);
 if(last){
  const canChoose=data.simulated && r.alert && r.age<cfg.maximum && !data.decisions?.some(v=>v.event_id===r.event)
   && last===reviews.at(-1) && !data.rows.slice(pos+1).some(v=>reviews.some(x=>x.event_id===v.event));
  show('options',canChoose);
  $('elapsed').textContent=last.reviewSeconds==null?'':'화면 확인부터 저장까지 '+last.reviewSeconds+'초';
  $('audit').textContent=r.ref+' · '+(last.action==='hold'?'보류':'조사 등록')+' · '+(last.note||'메모 없음')+
   (canChoose?'  |  선택하면 이후 모의 작업과 비용을 다시 계산합니다. 작업별 1회만 가능하며 설정한 상한은 유지합니다.':'  |  '+(action[r.action]||'재생 기록 유지'));
 }
 $('log').innerHTML=data.rows.slice(Math.max(0,pos-6),pos+1).reverse().map((v,j)=>{
  const rec=reviews.filter(x=>x.event_id===v.event).at(-1);
  return '<tr data-pos="'+(pos-j)+'" class="'+(j?'':'selected')+'"><td>'+(pos-j+1)+'</td><td>'+esc(v.tool)+'</td><td>'+esc(v.ref)+'</td><td>'+(v.score?.toFixed(4)??'—')+'</td><td>'+status(v)+'</td><td>'+(v.vb==null?'미측정':v.vb.toFixed(3)+' mm')+'</td><td>'+(action[v.action]||'—')+'</td><td>'+(rec?(rec.action==='hold'?'보류':'조사 등록'):'—')+'</td></tr>';
 }).join('');
}
function move(i,auto=false){
 if(!auto)stop();hideWidget();pos=Math.min(data.rows.length-1,Math.max(0,i));
 if(pos===data.rows.length-1||($('pause').checked&&attention(data.rows[pos],pos)))stop();
 draw();
}
function costs(m){
 const stop=2*m.checks+8*m.replacements;
 const total=m.replacements*cfg.toolCost+stop*cfg.stopCost+2*m.checks*cfg.labor/60+m.over*cfg.loss;
 return {stop,total,duration:m.rows*5+stop};
}
function economics(){
 if(!data.simulated)return null;
 const a=costs(data.fixed),b=costs(data.metrics),delta=a.total-b.total,month=delta*cfg.batches,first=cfg.setup+cfg.annual+cfg.internal;
 const avoided=data.fixed.over-data.metrics.over;
 const baseDelta=delta-avoided*cfg.loss;
 const breakEvenPerAvoided=avoided>0?Math.max(0,Math.ceil((first/(12*cfg.batches)-baseDelta)/avoided)):null;
 return {fixed:a,assisted:b,delta,month,first,net:month*12-first,avoided,breakEvenPerAvoided,
  minutes:{operation:5,check:2,change:8}};
}
function shifts(){
 if(data.source==='nasa')return [];
 const groups=new Map();
 for(const r of data.rows){
  const k=Math.floor(r.minute/cfg.shift)+1;
  if(!groups.has(k))groups.set(k,{shift:k,count:0,alerts:0,fp:0,unknown:0,missingVB:0});
  const g=groups.get(k);g.count++;
  if(r.alert)g.alerts++;
  if(r.vb==null)g.missingVB++;
  else if(r.alert && r.vb<data.wear_limit)g.fp++;
  if(r.alert==null)g.unknown++;
 }
 return [...groups.values()];
}
function audit(){
 const groups=shifts();
 show('shiftCard',groups.length>0);
 $('shifts').innerHTML='<div class="scroll"><table><tr><th>교대</th><th>작업</th><th>경보</th><th>정상 중 경보</th><th>판단 불가</th><th>VB 미측정</th></tr>'+
 groups.map(g=>'<tr>'+Object.values(g).map(v=>'<td>'+v+'</td>').join('')+'</tr>').join('')+'</table></div><p>누적 0분부터 '+cfg.shift+'분 단위로 가공 종료 시점을 집계합니다. 작업이 있는 구간만 표시하며 마지막 구간은 일부일 수 있습니다. 미측정 작업의 오경보 여부는 알 수 없습니다.</p>';
 show('record',!!reviews.length);
 $('record').innerHTML='<h2>담당자 확인 및 조치</h2>'+reviews.map(v=>{
  const r=data.rows.find(x=>x.event===v.event_id),d=data.decisions?.find(x=>x.review_id===v.review_id);
  return '<p>'+esc(r?.ref)+' · '+esc(v.actor)+' · '+esc(new Date(v.created).toLocaleString('ko-KR'))+' · '+(v.action==='hold'?'보류':'조사 등록')+' · '+(v.reviewSeconds==null?'시간 미상':v.reviewSeconds+'초')+' · '+esc(v.note||'메모 없음')+(d?' · '+action[d.choice]:'')+'</p>';
 }).join('')+'<p>표시 시간은 위젯 결과 표시부터 기록 저장까지입니다. 실제 설비 조치 시간과 구분합니다.</p>';
}
$('print').onclick=()=>window.print();
let comparison;
function renderTrial(){
 show('trialCard',!!comparison&&!!data?.simulated&&data.model_sha256===comparison.sha);
 if($('trialCard').hidden)return;
 const pairs=comparison.pairs.filter(r=>r.mode===data.source);
 const table=pairs.map(r=>{
  const avg=(key,k)=>fmt(r[key][k]/r.count);
  const avgCost=key=>won((r[key].checks*(2*cfg.stopCost+cfg.labor/30)+r[key].replacements*(cfg.toolCost+8*cfg.stopCost)+r[key].over*cfg.loss)/r.count);
  return '<tr><td>'+r.cap+'회</td><td>'+avg('before','over')+' → '+avg('after','over')+'</td><td>'+avg('before','checks')+' → '+avg('after','checks')+'</td><td>'+avg('before','fp')+' → '+avg('after','fp')+'</td><td>'+avgCost('before')+' → '+avgCost('after')+'</td></tr>';
 }).join('');
 $('trialResult').innerHTML='<p>NASA 밀링 · '+desc[data.source]+' · 기존 → 후보 · 72건씩 시드 42~51의 평균입니다. 아래 고정 시험에는 현재 화면의 수동 조치를 포함하지 않습니다.</p><div class="scroll"><table><tr><th>상한</th><th>기준 이상 작업</th><th>점검</th><th>정상 중 경보</th><th>가정 비용</th></tr>'+table+'</table></div><p>80회 모의 비교에서 후보의 점검 부담이 늘어난 조건이 있어 기존 점수를 유지했습니다. 비용은 현재 가정으로 다시 계산하며, 모델 평가 당시에는 기준 이상 작업당 2만 원을 가정했습니다.</p><p>전류 비율 경고는 마모 판정과 별개입니다. 모의 편향 20회에서 모두 감지했고, 나머지 60회에서는 발생하지 않았습니다. 실제 공장 성능은 별도 확인이 필요합니다.</p>';
}
fetch('./trial.json').then(r=>r.json()).then(r=>{comparison=r;if(data)renderTrial()}).catch(()=>error('비교 자료를 불러오지 못했습니다. 새로고침하세요.'));
function attention(r,i){
 return r.alert!==false||(r.watch?.dc_shift&&!data.rows[i-1]?.watch?.dc_shift);
}
function compare(){
 renderTrial();
 audit();
 const m=data.metrics,f=data.fixed,e=economics();
 $('summary').textContent=(data.simulated?'모의 생산 비교':'기록 재생 평가')+' · 전체 '+m.rows+'건'+(data.decisions?' · 담당자 개입 '+data.decisions.length+'회':'');
 $('metrics').innerHTML=[['경보',m.alerts+'건','판단 불가 '+m.unknown+'건'],['마모 기준 검출률',percent(m.tp,m.tp+m.fn),'검출 '+m.tp+' / 놓침 '+m.fn],['정상 오경보율',percent(m.fp,m.fp+m.tn),'오경보 '+m.fp+' / 정상 '+(m.fp+m.tn)],['첫 경보 선행 중앙값',m.lead==null?'—':m.lead+'분','선행·동시 '+m.lead_tools+' / 기준 도달 공구 '+m.crossed]].map(([k,v,h])=>'<div><span>'+k+'</span><b>'+v+'</b><span>'+h+'</span></div>').join('');
 $('explain').textContent=desc[data.source]+(data.simulated?' · 합성 시험 · 시드 '+cfg.seed+' · 교체 주기 '+cfg.interval+' / 상한 '+cfg.maximum:'')+' · 마모 기준 '+data.wear_limit+' mm 이상 · 판단 가능하나 미측정 '+m.unlabelled+'건';
 show('policy',!!e);
 if(e){
  const table=[['교체 횟수',f.replacements,m.replacements],['추가 점검',0,m.checks],['기준 이상 작업',f.over,m.over],['정지 시간(분)',e.fixed.stop,e.assisted.stop],['총 소요 시간(분)',e.fixed.duration,e.assisted.duration],['추정 비용(원)',e.fixed.total,e.assisted.total]];
  $('diff').innerHTML='<div class="scroll"><table><tr><th>항목</th><th>주기 '+cfg.interval+'회</th><th>MILG 상한 '+cfg.maximum+'회</th></tr>'+table.map(([k,a,b])=>'<tr><td>'+k+'</td><td>'+fmt(a)+'</td><td>'+fmt(b)+'</td></tr>').join('')+'</table></div><p>같은 수량과 난수로 비교합니다. 경보 또는 결측 시 2분 점검으로 모의 마모를 정확히 안다고 가정합니다. 기준 이상이거나 상한에 도달하면 교체합니다. 마지막 작업 직후 조치도 포함합니다.</p>';
  $('gain').innerHTML=line('묶음당 비용 차이',won(e.delta))+line('월 추정 편익 · '+cfg.batches+'묶음',won(e.month))+line('첫해 도입비 포함 월 손익분기',won(e.first/12))+line('갱신 시 월 손익분기',won(cfg.annual/12))+line('첫해 순편익',won(e.net))+line('첫해 회수에 필요한 기준 초과 1건당 손실',e.breakEvenPerAvoided==null?'감소 건수 없음':won(e.breakEvenPerAvoided))+
   '<p class="warning warn">'+(cfg.maximum>cfg.interval?'기존 교체 주기를 늘린 시험입니다. ':'')+(m.over>f.over?'마모 기준 이상 작업이 늘었습니다. 교체 연장을 권장할 근거가 없습니다.':e.net<0?'현재 가정으로는 첫해 도입비를 회수하지 못합니다.':'모의 계산상 첫해 회수 가능 · 실측 비용으로 재확인하세요.')+'</p><p>공구비 + 정지분 × 분당 손실 + 점검 인건비 + 기준 이상 작업 × 가정 손실. 마모 초과는 제품 불량과 다릅니다. 동일 생산량을 반복할 수 있을 때의 추정입니다.</p>';
 }
 if(data.automatic_metrics){
  const auto=data.automatic_metrics;
  $('diff').innerHTML+='<p class="warning warn">담당자 개입 전 → 후 · 기준 이상 '+auto.over+' → '+m.over+'건 / 교체 '+auto.replacements+' → '+m.replacements+'회 / 비용 '+won(costs(auto).total)+' → '+won(e.assisted.total)+'</p>';
 }
 $('quality').innerHTML=(e?'<p>비용 가정 · 공구 '+won(cfg.toolCost)+' / 정지 1분 '+won(cfg.stopCost)+' / 점검 시급 '+won(cfg.labor)+' / 기준 이상 작업당 '+won(cfg.loss)+' / 초기 연동 '+won(cfg.setup)+' / 연간 '+won(cfg.annual)+' / 고객 자체 비용 '+won(cfg.internal)+'</p>':'')+line('정답이 있고 판단 가능한 작업',m.tp+m.tn+m.fp+m.fn+'건')+line('정상 중 무경보',m.tn+'건')+line('모델 SHA-256',data.model_sha256.slice(0,16)+'…')+
 '<p>선행시간은 최초 기준 도달 시점에서 첫 경보 시점을 뺀 값입니다. 도달 전 또는 동시에 경보가 있었던 공구만 포함합니다. 오경보도 선행으로 잡힐 수 있습니다. 센서가 누락된 작업은 판단 불가로 따로 셉니다.</p><p>'+(e?'NASA 기록에서 모의 마모에 가까운 센서 벡터를 뽑아 교란한 합성 시험입니다. 현장 성능·실제 수익의 증거로 사용할 수 없습니다.':data.source==='nasa'?'NASA의 기존 측정값(vb)만 사용합니다. 보간값은 제외하며 공구 간 시간축은 독립적입니다. 기존 학습 자료가 포함돼 독립 시험이 아닙니다.':'업로드한 요약 센서값만 입력합니다. VB는 이후 비교 전용입니다. 입력 단위와 측정 근거가 일치해야 합니다.')+'</p>';
}

function download(name,text,type='text/csv'){
 const url=URL.createObjectURL(new Blob([type==='text/csv'?'\ufeff':'',text],{type}));
 const a=document.createElement('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),5000);
}
function confirmRun(){return !reviews.length||confirm('새 실행은 현재 조사 기록을 초기화합니다. 필요한 결과를 저장하셨나요?')}
document.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>{if(data)tab(b.dataset.tab)});
$('seek').oninput=()=>move(+$('seek').value);
$('play').onclick=()=>{
 if(timer)return stop();
 if(pos===data.rows.length-1)move(0);
 hideWidget();$('play').textContent='Ⅱ 정지';$('cell').classList.add('playing');
 timer=setInterval(()=>move(pos+1,true),+$('speed').value);
};
$('speed').onchange=()=>{if(timer){stop();$('play').click()}};
$('reset').onclick=()=>move(0);
$('step').onclick=()=>move(pos+1);
$('next').onclick=()=>{const i=data.rows.findIndex((r,i)=>i>pos&&attention(r,i));if(i>=0)move(i)};
$('log').onclick=e=>{const tr=e.target.closest('tr');if(tr)move(+tr.dataset.pos)};
$('widget').onclick=async()=>{
 stop();error();const r=data.rows[pos];widget.hidden=false;
 try{await widget.analyze({process:'mct_nasa',lot_id:r.lot,cycle_id:r.event,display_label:r.ref})}
 catch(e){if(e.name!=='AbortError')error(e.message)}
};
widget.addEventListener('milg:review',e=>{
 if(data.rows.some(r=>r.event===e.detail.event_id)){
  const at=shown?.id===e.detail.event_id?shown.at:null;
  reviews.push({...e.detail,shownAt:at&&new Date(at).toISOString(),reviewSeconds:at&&Math.round((Date.now()-at)/100)/10});
  widget.$('#message').textContent='실험 기록 저장 완료 · 패널을 닫으면 담당자 판단을 확인할 수 있습니다.';
  draw();audit();
 }
});
async function decide(choice){
 if(busy)return;
 const last=reviews.at(-1);
 stop();hideWidget();busy=true;error();
 $('workspace').inert=true;show('loading',true);
 try{
  const response=await fetch('/api/decision',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},
   body:JSON.stringify({event_id:last.event_id,review_id:last.review_id,choice})});
  const result=await response.json();if(!response.ok)throw Error(result.error);
  data=result;draw();compare();
 }catch(e){error(e.message)}
 finally{busy=false;$('workspace').inert=false;show('loading',false)}
}
for(const id of ['replace','defer'])$(id).onclick=()=>decide(id);
$('mode').onchange=()=>{
 stop();if(!confirmRun()){$('mode').value=data.source;return}
 if($('mode').value==='csv')$('import').showModal();else run($('mode').value);
};
$('import').oncancel=$('cancel').onclick=()=>{$('mode').value=data.source;$('import').close()};
$('importGo').onclick=async()=>{
 const file=$('upload').files[0];
 if(!file||file.size>1400000)return alert('1.4MB 이하 CSV를 선택하세요.');
 $('import').close();await run('csv',await file.text());
};
$('template').onclick=()=>download('milg-example.csv','cycle_id,lot_id,tool,minute,'+keys.join(',')+',vb\nDEMO-1,SAMPLE,T01,5,1.019,4.01,0.636,0.284,0.104,0.136,0.1\nDEMO-2,SAMPLE,T01,10,1.2,4.8,0.7,,0.11,0.13,\n');
$('field').onclick=()=>download('milg-field-log.csv','출처,사업장별칭,설비,품목,프로그램,교대,작업ID,LOT,공구회차,작업종료시각,마모검사시각,실측VB_mm,검사근거,기존교체기준,경보시각,모델버전,확인시각,담당자,조치시각,조치내용,실제점검분,중단분,공구비,직접손실,증빙ID\n');
$('planSave').onclick=()=>{
 if(!$('plan').querySelector('input:invalid')){
  try{localStorage.setItem('milg-factory-plan',JSON.stringify(getPlan()));$('saved').textContent='저장됨'}catch{error('이 브라우저의 저장 권한을 확인하세요.')}
 }else error('비용은 0 이상의 정수로 입력하세요.');
};
$('setup').onclick=$('costedit').onclick=()=>{if(busy)return;stop();setup();$('settings').showModal()};
$('close').onclick=()=>$('settings').close();
$('settingsForm').onsubmit=e=>{
 e.preventDefault();const v=Object.fromEntries(Object.keys(spec).map(k=>[k,+$('f_'+k).value]));
 $('settings').close();
 if(!data||data.simulated&&['jobs','seed','interval','maximum'].some(k=>cfg[k]!==v[k])){
  if(confirmRun())run(data?.source||'wear',sourceCsv,v);
 }else{cfg=v;compare();margins()}
};
$('save').onclick=()=>{
 if(!data||busy)return;
 stop();download('MILG-'+data.source+'-'+data.id+'.json',JSON.stringify({...data,assumptions:cfg,economics:economics(),shifts:shifts(),trial:data.simulated&&comparison?.sha===data.model_sha256?comparison:null,reviews,plan:getPlan(),limitations:'Local experiment only. Not production validation. Reviews do not control equipment. No training.'},null,2),'application/json')
};
setup();plan();run('wear');
