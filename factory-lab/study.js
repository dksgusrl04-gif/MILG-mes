'use strict';
const $=id=>document.getElementById(id);
let data, nasa=true, rows=[], pos=0, limit, before, unit, after;
const statusName={train:'학습 기록',validation:'검증 기록',test:'시험 기록'};
function matching(){
 return data.nasa.filter(r=>['depth','material','feed'].every(k=>r[k]===Number($(k).value)));
}
function tools(){
 const options=[...new Set(matching().map(r=>r.tool))].reverse();
 $('tool').replaceChildren(...options.map(t=>new Option(t,t)));
}
function metrics(rows,k){
 let positives=0,hit=0,fp=0;
 for(const r of rows){if(r.vb>=limit){positives++;hit+=r[k]}else fp+=r[k]}
 return {n:rows.length,positives,hit,fp,fn:positives-hit,negatives:rows.length-positives};
}
function compare(){
 const a=metrics(rows,'ref'),b=metrics(rows,'trial');
 const kpi=(title,v,detail)=>'<div><span>'+title+'</span><b>'+v+'</b><span>'+detail+'</span></div>';
 $('metrics').innerHTML=kpi('선택 기록',a.n+'건','마모 기준 이상 '+a.positives+'건')+
  kpi('검출',a.hit+' → '+b.hit+'건',before+' → '+after)+
  kpi('미검출',a.fn+' → '+b.fn+'건','기준 이상 중 미경보')+
  kpi('오경보',a.fp+' → '+b.fp+'건','정상 '+a.negatives+'건 중');
 $('comparison').innerHTML=[[before,a],[after,b]].map(([name,m])=>'<tr><td>'+name+'</td><td>'+m.n+
 '</td><td>'+m.hit+' / '+m.positives+'</td><td>'+m.fn+'</td><td>'+m.fp+' / '+m.negatives+'</td><td>'+(m.hit+m.fp)+'</td></tr>').join('');
 $('limit').textContent='VB ≥ '+limit+' '+unit;
 $('seek').max=rows.length-1;
 const i=rows.findIndex(r=>r.ref!==r.trial);
 draw(i>=0?i:Math.max(0,rows.findIndex(r=>r.vb>=limit)));
}
function update(){
 $('recipe').hidden=!nasa;$('plant').hidden=nasa;
 $('nasa').setAttribute('aria-pressed',String(nasa));$('stiehl').setAttribute('aria-pressed',String(!nasa));
 unit=nasa?'mm':'µm';limit=data.limits[nasa?0:1];before=nasa?'기존 모델':'시간 기준';after='후보';
 if(nasa){
  const index=Number($('gain').value);
  rows=matching().filter(r=>r.tool===$('tool').value).map(r=>({
   run:r.run,time:r.time,vb:r.vb,stage:r.stage,wave:r.wave.map(pair=>pair.map(v=>v*data.gains[index])),
   ref:r.decisions[index][0],trial:r.decisions[index][1]
  }));
  $('phase').textContent=statusName[rows[0].stage]+(index===1?' · 원본 신호':' · 신호 배율 모의 변경');
  $('signal').textContent='주축 DC · 파형 범위';
  $('method').textContent='같은 가공 조건의 실측 기록만 선택됩니다. 주축 DC 신호에 배율을 적용해 두 모델의 점수를 미리 다시 계산했습니다. 그래프는 원시 파형을 48구간으로 나눈 최솟값과 최댓값입니다. 마모 실측값이 없거나 센서가 손상된 작업은 제외했습니다. 학습·검증 기록은 독립 성능 평가에 사용할 수 없습니다.';
 }else{
  const m=data.machines[$('machine').selectedIndex],factor=Number($('period').value);
  const policy=$('policy').value;
  if(policy==='confirm')before='기존 후보';
  after=policy==='original'?'기존 후보':'보정 후';
  rows=m.rows.map(([run,time,torque,vb,clock,prior],i)=>{
   const manual=time>m.limit*factor;
   const ref=policy==='confirm'?Number(prior||manual):clock;
   const trial=Number((policy==='original'?prior:m.confirmed[i])||manual);
   return {run,time,torque,vb,ref,trial};
  });
  $('phase').textContent='설비별 세 번째 공구 · '+(factor===1?'기준 비교':'점검 시점 모의 변경');
  $('clock').textContent='누적 접촉 시간 기준 '+m.limit+' → '+Number((m.limit*factor).toFixed(1))+' (원자료 단위)';
  $('signal').textContent='주축 토크 추이 · RMS';
  $('method').textContent='설비별로 공구 번호 순서상 앞선 두 공구의 기록을 학습과 보정에 사용했습니다. 후보는 기존 시간 경보를 유지하고 토크·절삭력 변화에 따라 조기 점검을 추가합니다. 보정 후에는 과거 공구 수명 편차가 큰 경우에만 추가 경보 신호가 지속되는지 확인합니다. 점검 시점 변경은 기존 후보와 보정 후 양쪽에 동일하게 적용됩니다. 교체 이후의 마모나 비용 변화는 가정하지 않습니다.';
 }
 compare();
}
function canvas(el){
 const w=el.clientWidth,h=el.clientHeight,d=window.devicePixelRatio||1;
 el.width=Math.round(w*d);el.height=Math.round(h*d);
 const c=el.getContext('2d');c.scale(d,d);return {w,h,c};
}
function chart(id,points,marker,selection){
 const {w,h,c}=canvas($(id));
 const low=Math.min(0,...points.flat()),high=Math.max(.01,marker||0,...points.flat());
 const y=v=>h-15-(h-30)*(v-low)/(high-low),x=i=>(i+.5)*w/points.length;
 c.fillStyle='#f7f9fd';c.fillRect(0,0,w,h);
 c.font='11px Arial';c.fillStyle='#526581';
 c.fillText(Number(high.toFixed(3)),5,11);c.fillText(Number(low.toFixed(3)),5,h-2);
 if(marker){
  c.strokeStyle='#c57822';c.setLineDash([5,4]);c.beginPath();c.moveTo(0,y(marker));c.lineTo(w,y(marker));c.stroke();c.setLineDash([]);
 }
 c.strokeStyle='#4253d6';c.lineWidth=1.8;c.beginPath();
 if(selection){
  points.forEach((v,i)=>c.lineTo(x(i),y(v)));c.stroke();
  c.fillStyle='#4253d6';c.beginPath();c.arc(x(pos),y(points[pos]),4,0,Math.PI*2);c.fill();
  c.strokeStyle='#162b45';c.lineWidth=1;c.beginPath();c.moveTo(x(pos),0);c.lineTo(x(pos),h);c.stroke();
 }else{
  c.strokeStyle='#058e93';c.lineWidth=Math.max(2,w/points.length*.68);
  points.forEach(([a,b],i)=>{c.moveTo(x(i),y(a));c.lineTo(x(i),y(b))});c.stroke();
 }
}
function pick(e){
 const r=e.currentTarget.getBoundingClientRect();
 draw(Math.floor(rows.length*(e.clientX-r.left)/r.width));
}
function draw(i){
 pos=Math.min(rows.length-1,Math.max(0,i));
 const r=rows[pos],bad=r.vb>=limit;
 $('replay').hidden=true;
 $('preview').hidden=nasa||$('period').value!=='1';
 $('seek').value=pos;$('prev').disabled=!pos;$('next').disabled=pos===rows.length-1;
 $('diff').disabled=rows.every(v=>v.ref===v.trial);
 $('counter').textContent=(pos+1)+' / '+rows.length+'건';
 chart('trend',rows.map(x=>x.vb),limit,true);
 if(nasa)chart('wave',r.wave,null,false);else chart('wave',rows.map(x=>x.torque),null,true);
 $('wave').onclick=nasa?null:pick;
 $('lanes').replaceChildren();
 for(const [k,title] of [['vb','실측'],['ref',before],['trial',after]]){
  const box=document.createElement('div'),bar=document.createElement('canvas');
  bar.className='lane';bar.onclick=pick;bar.setAttribute('aria-label',title+' 판정 이력');box.append(title,bar);$('lanes').append(box);
  const {c,w,h}=canvas(bar);
  rows.forEach((v,j)=>{
   const b=v.vb>=limit;
   c.fillStyle=k==='vb'?(b?'#4253be':'#e7edf6'):v[k]?(b?'#009786':'#f6ad3c'):b?'#db495a':'#e7edf6';
   c.fillRect(j*w/rows.length,0,w/rows.length+.5,h);
  });
  c.strokeStyle='#142341';c.strokeRect(pos*w/rows.length+.5,.5,Math.max(1,w/rows.length-1),h-1);
 }
 const decision=k=>r[k]?(bad?'검출':'오경보'):(bad?'미검출':'정상 범위');
 $('reading').innerHTML=[['작업 '+r.run+'회차',nasa?r.time+'분 경과':'누적 접촉 '+r.time],['실측 마모',r.vb+' '+unit],
 [before,decision('ref')],[after,decision('trial')]].map(([k,v])=>'<div>'+k+'<strong>'+v+'</strong></div>').join('');
 $('advice').textContent=r.ref&&!r.trial?(bad?'보정 후 기준 이상 마모를 놓쳤습니다.':'기존 후보의 오경보를 줄였습니다. 지정된 시간 점검은 유지합니다.'):
 r.trial!==r.ref?(bad?'기존 기준이 놓친 마모를 후보가 잡았습니다.':'후보가 정상 작업에 추가 경보를 냈습니다.'):
 (bad&&!r.trial?'두 방식 모두 기준 이상 마모를 놓쳤습니다.':'두 방식의 판정이 같습니다.');
}
function reset(){
 for(const id of ['material','depth','feed','machine','period','policy'])$(id).selectedIndex=0;
 $('gain').selectedIndex=1;tools();update();
}
async function start(){
 const res=await fetch('./study.json');if(!res.ok)throw Error();
 data=await res.json();if(data.version!==1||data.nasa.length!==145||data.machines.length!==3||data.machines.some(m=>m.confirmed?.length!==m.rows.length))throw Error();
 $('machine').replaceChildren(...data.machines.map(m=>new Option(m.machine+' · '+m.tool,m.machine)));
 $('notice').hidden=true;$('lab').hidden=false;
 for(const id of ['material','depth','feed'])$(id).onchange=()=>{tools();update()};
 for(const id of ['tool','machine','gain','period','policy'])$(id).onchange=update;
 $('nasa').onclick=()=>{nasa=true;update()};$('stiehl').onclick=()=>{nasa=false;update()};
 $('preview').onclick=()=>{
  if(nasa||$('period').value!=='1')return;
  const m=data.machines[$('machine').selectedIndex], [run,, ,vb,clock,prior]=m.rows[pos];
  const widget=$('replay');
  widget.previewComparison(m.tool+' · '+run+'회차','공개 실험 · 실측 마모 '+vb+' µm / 기준 '+limit+' µm',
    {status:'shadow',scheduled:Boolean(clock),prior:Boolean(prior),confirmed:Boolean(m.confirmed[pos])});
  widget.hidden=false;
 };
 $('reset').onclick=reset;$('prev').onclick=()=>draw(pos-1);$('next').onclick=()=>draw(pos+1);
 $('seek').oninput=e=>draw(Number(e.target.value));$('trend').onclick=pick;
 $('diff').onclick=()=>{for(let d=1;d<=rows.length;d++){const j=(d+pos)%rows.length;if(rows[j].ref!==rows[j].trial)return draw(j)}};
 $('save').onclick=()=>{
  const controls=nasa?['material','feed','depth','tool','gain']:['machine','period','policy'];
  const settings=Object.fromEntries(controls.map(k=>[k,k==='gain'?data.gains[$(k).selectedIndex]:$(k).value]));
  const result={research_only:true,version:data.version,settings,limit,unit,reference:metrics(rows,'ref'),candidate:metrics(rows,'trial'),rows};
  const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(result)],{type:'application/json'}));a.download='MILG-'+(nasa?'NASA':'Stiehl')+'-study.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1500);
 };
 reset();window.addEventListener('resize',()=>draw(pos));
}
start().catch(()=>{$('lab').hidden=true;$('notice').hidden=false;$('notice').textContent='실험 기록을 열지 못했습니다. 잠시 후 새로고침하세요.'});
