'use strict';
// Public data only. Every entry is a pre-scored cycle at a possible tool age.
// The browser computes the policy path, time, metrics and costs, never model weights.
const simulation=(()=>{
 const uid=()=>crypto.randomUUID().slice(0,12);
 const now=()=>new Date().toISOString();
 let table,active,reviewId=0;
 function summarize(rows,limit){
  const m={tp:0,fp:0,tn:0,fn:0,unknown:0,unlabelled:0,alerts:0,replacements:0,checks:0,over:0,rows:rows.length};
  const first=new Map(),crossed=new Set(),lead=[];
  for(const r of rows){
   const {alert:a,vb:v,tool:t}=r;
   if(r.replace)m.replacements++;
   if(r.inspect)m.checks++;
   if(a){m.alerts++;if(!first.has(t))first.set(t,r.minute)}
   if(v!=null && v>=limit){
    m.over++;
    if(!crossed.has(t)&&first.has(t))lead.push(+(r.minute-first.get(t)).toFixed(3));
    crossed.add(t);
   }
   if(a==null)m.unknown++;
   else if(v==null)m.unlabelled++;
   else m[(a===(v>=limit)?'t':'f')+(a?'p':'n')]++;
  }
  lead.sort((a,b)=>a-b);
  const k=lead.length;
  return {...m,lead:k?(lead[Math.floor((k-1)/2)]+lead[Math.floor(k/2)])/2:null,lead_tools:k,crossed:crossed.size};
 }
 function unpack(v,missing=false){
  const sensors=Object.fromEntries(keys.map((k,i)=>[k,v[i+1]]));
  if(missing)sensors.vib_spindle=null;
  return {vb:v[0],sensors,score:missing?null:v[7],alert:missing?null:v[8],
    positive:missing?null:keys[v[10]],top:missing?[]:v[9].map(i=>({feature:keys[i],measured_value:sensors[keys[i]]}))};
 }
 function annotate(rows){
  const tools=new Map();
  let flags=[];
  const median=a=>{const b=[...a].sort((x,y)=>x-y),n=b.length;return (b[Math.floor(n/2)]+b[Math.floor((n-1)/2)])/2};
  for(const r of rows){
   if(r.alert==null){flags=[];continue}
   const x=keys.map(k=>r.sensors[k]);
   const s=tools.get(r.tool)||{anchor:x,last:[],load:0,step:0,prev:[],repeat:x.map(()=>0)};
   const level=median(x.map((v,i)=>Math.max(-3,Math.min(3,Math.log((v+1e-6)/(s.anchor[i]+1e-6))))));
   const trend=s.last.length?level-median(s.last):0;
   s.last=[...s.last,level].slice(-4);s.load+=Math.exp(level);s.step++;
   s.repeat=x.map((v,i)=>v===s.prev[i]?s.repeat[i]+1:1);s.prev=x;
   flags=[...flags,x[0]>0&&x[1]>4.6*x[0]].slice(-5);
   r.watch={step:s.step,relative_load:+s.load.toFixed(4),trend:+trend.toFixed(5),
    flat_channels:keys.filter((k,i)=>s.repeat[i]>=4),dc_shift:flags.length===5&&flags.filter(Boolean).length>=3};
   tools.set(r.tool,s);
  }
 }
 function path(cfg,assisted,choices={}){
  let serial=1,age=0,minute=0;
  const limit=assisted?cfg.maximum:cfg.interval;
  const pad=(x,n=2)=>String(x).padStart(n,'0');
  return table.rows.map((batch,i)=>{
   const ref='OP-'+pad(i+1,3),tool='T'+pad(serial);
   const row=unpack(batch[age],cfg.mode==='offline'&&i>=24&&i<28);
   minute+=5;age++;
   const inspect=assisted && row.alert!==false,due=age>=limit;
   const choice=choices[ref];
   const replace=due || (choice?choice==='replace':inspect && row.vb>=table.limit);
   const action=choice||(due?'limit':replace?'change':inspect?'check':'continue');
   const result={...row,ref,lot:'SIM-'+pad(1+Math.floor(i/12)),age,tool,inspect,replace,action,minute};
   minute+=2*Number(inspect)+8*Number(replace);
   if(replace){serial++;age=0}
   return result;
  });
 }
 async function run(c){
  const real=c.mode==='nasa';
  const name=real?'nasa':(c.mode==='offline'?'standard':c.mode)+'-'+c.seed;
  if(table?.name!==name){
   const response=await fetch('./data/'+name+'.json');
   if(!response.ok)throw Error('실험 자료를 불러올 수 없습니다. 새로고침해 주세요.');
   const t=await response.json();
   if(t.name!==name || t.rows.length!==(real?167:72) || t.sha.slice(0,8)!=='7fd1d672')throw Error('자료 버전이 다릅니다. 새로고침해 주세요.');
   table=t;
  }
  const id=uid();
  const rows=real?table.rows.map(([ref,tool,minute,v])=>({...unpack(v),ref,tool,minute,lot:'NASA-'+tool})):path(c,true);
  annotate(rows);
  rows.forEach((r,i)=>r.event=id+'-'+i);
  const baseline=real?null:path(c,false);
  active={id,created:now(),config:c,source:c.mode,simulated:!real,field_validated:false,
    scoring:'precomputed public examples',model_sha256:table.sha,threshold:table.threshold,wear_limit:table.limit,
    rows,metrics:summarize(rows,table.limit),baseline,fixed:real?null:summarize(baseline,table.limit)};
  return active;
 }
 function decision(last,choice){
  const i=active.rows.findIndex(r=>r.event===last.event_id),r=active.rows[i];
  if(!active.simulated||!r?.alert||r.age>=active.config.maximum||!['replace','defer'].includes(choice)
    ||active.decisions?.some(d=>d.ref>=r.ref))throw Error('현재 경보에서만 모의 판단을 변경할 수 있습니다.');
  const decisions=[...(active.decisions||[]),{event_id:r.event,ref:r.ref,review_id:last.review_id,choice,created:now()}];
  const rows=path(active.config,true,Object.fromEntries(decisions.map(d=>[d.ref,d.choice])));
  const id=uid();
  annotate(rows);
  rows.forEach((v,j)=>v.event=j<=i?active.rows[j].event:id+'-'+j);
  active={...active,rows,decisions,automatic_metrics:active.automatic_metrics||active.metrics,metrics:summarize(rows,table.limit)};
  return active;
 }
 async function widgetRequest(route,b){
  const row=active.rows.find(r=>r.event===(b.cycle_id||b.event_id));
  if(!row||row.alert==null)throw Error('다시 작업을 선택해 주세요.');
  if(route==='/api/cycle')return {mct_watch:row.watch,event_id:row.event,process:'mct_nasa',release:table.sha.slice(0,8),
   decision_status:'experimental_alert',rows:[{p:row.score,alert:row.alert,top:row.top}]};
  if(route==='/api/review')return {...b,created:now(),review_id:++reviewId,training_performed:false};
  throw Error('공개 체험판에서는 지원하지 않는 기능입니다.');
 }
 return {run,decision,widgetRequest};
})();
