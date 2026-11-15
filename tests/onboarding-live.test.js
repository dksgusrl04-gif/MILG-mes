const fs=require('fs'),path=require('path'),assert=require('assert'),net=require('net');
const {spawn,spawnSync}=require('child_process'),{chromium}=require('playwright');
const repo=path.resolve(__dirname,'..'),ai=process.env.MILG_TEST_AI_ROOT||path.join(repo,'ai');
const python=process.env.MILG_TEST_PYTHON||'python',source=process.env.MILG_TEST_STATE||path.join(ai,'state');
const out=path.join(repo,'ai','reports','delivery-onboarding');fs.mkdirSync(out,{recursive:true});
const state=fs.mkdtempSync(path.join(out,'state-'));fs.copyFileSync(path.join(source,'pilot-active.json'),path.join(state,'pilot-active.json'));
let server,browser;
(async()=>{try{
 const port=await new Promise(resolve=>{const s=net.createServer();s.listen(0,'127.0.0.1',()=>{const p=s.address().port;s.close(()=>resolve(p))})});const base='http://127.0.0.1:'+port;
 server=spawn(python,['-X','utf8','-u','-m','mlng_ai.pilot','serve','--state',state,'--port',String(port)],{cwd:ai,stdio:'ignore',env:{...process.env,OMP_NUM_THREADS:'2',OPENBLAS_NUM_THREADS:'2'}});
 for(let i=0;i<150;i++){try{if((await fetch(base+'/connect')).ok)break}catch{}await new Promise(r=>setTimeout(r,100))}
 const token=fs.readFileSync(path.join(state,'pilot-token.txt'),'utf8').trim(),admin=fs.readFileSync(path.join(state,'pilot-admin-token.txt'),'utf8').trim();
 const api=async(name,body={},auth=admin)=>{const r=await fetch(base+'/api/'+name,{method:'POST',headers:{'Content-Type':'application/json',Authorization:'Bearer '+auth},body:JSON.stringify(body)});return {status:r.status,data:await r.json()}};
 assert.strictEqual((await api('onboarding/profiles',{},token)).status,401);
 browser=await chromium.launch({channel:process.env.MILG_TEST_BROWSER||'chrome',headless:false,args:['--headless=new']});const page=await browser.newPage({viewport:{width:1440,height:1100}}),errors=[],external=[];
 page.on('pageerror',e=>errors.push(e.message));await page.route('**/*',route=>{if(new URL(route.request().url()).origin!==base){external.push(route.request().url());return route.abort()}return route.continue()});
 await page.goto(base+'/connect');await page.fill('#token',admin);
 const csv='작업번호,LOT,작업시각,current_ka,time_cycles\nA1,L1,2026-01-01T09:00:00+09:00,3,4\nA2,L1,2026-01-01T09:01:00+09:00,4,7\n';
 await page.setInputFiles('#file',{name:'welding.csv',mimeType:'text/csv',buffer:Buffer.from(csv)});await page.click('#inspect');await page.locator('#mappingCard').waitFor({state:'visible'});
 await page.selectOption('#process','spot_weld_aisi1010');assert.strictEqual(await page.inputValue('#cycle'),'작업번호');assert.strictEqual(await page.inputValue('#lot'),'LOT');
 await page.fill('#machine','TEST-WELDER');await page.fill('#part','AISI1010-FIXTURE');await page.fill('#program','test-v1');await page.check('#confirmed');
 await page.click('#trial');await page.locator('#trialCard').waitFor({state:'visible'});assert((await page.locator('#availability').innerText()).includes('모델 추론 가능'));
 assert.strictEqual((await api('status',{},token)).data.counts.events,0);
 // Any edited mapping requires a new trial before saving.
 await page.fill('#program','test-v2');assert(await page.locator('#trialCard').isHidden());await page.click('#trial');await page.locator('#trialCard').waitFor({state:'visible'});
 await page.screenshot({path:path.join(out,'wizard-trial.png'),fullPage:true});
 await page.click('#save');await page.locator('#savedCard').waitFor({state:'visible'});
 const profiles=(await api('onboarding/profiles')).data.profiles;assert.strictEqual(profiles.length,1);assert(profiles[0].enabled);
 fs.writeFileSync(path.join(profiles[0].inbox,'new.ready.csv'),csv);
 const worker=spawn(python,['-X','utf8','-m','mlng_ai.learning','tick','--state',state],{cwd:ai,stdio:'pipe'});let output='';worker.stdout.on('data',x=>output+=x);worker.stderr.on('data',x=>output+=x);
 await new Promise((resolve,reject)=>worker.on('exit',code=>code===0?resolve():reject(Error(output))));
 const count=(await api('status',{},token)).data.counts.events;assert.strictEqual(count,2);
 const rows=[{작업번호:'A1',LOT:'L1',작업시각:'2026-01-01T09:00:00+09:00',current_ka:'3',time_cycles:'4'}];
 assert.strictEqual((await api('onboarding/ingest',{profile_id:profiles[0].profile_id,records:rows},token)).status,200);
 assert.strictEqual((await api('status',{},token)).data.counts.events,2);
 await page.click('#list');await page.locator('#saved').getByText('신규 수신 중지').click();await page.locator('#saved').getByText('신규 수신 재개').waitFor();
 assert.strictEqual((await api('onboarding/ingest',{profile_id:profiles[0].profile_id,records:rows},token)).status,400);
 assert.deepStrictEqual(errors,[]);assert.deepStrictEqual(external,[]);
 assert.strictEqual(await page.evaluate(()=>Object.keys(localStorage).length+Object.keys(sessionStorage).length),0);
 const report={passed:true,module_root:ai,created:new Date().toISOString(),file_upload:true,mapping_suggestions:true,trial_inference_read_only:true,stale_trial_invalidated:true,
  saved_profile:true,worker_file_ingestion:true,idempotent_push:true,pause:true,external_requests:0,scope:'synthetic_connection_fixture_not_factory_accuracy'};
 fs.writeFileSync(path.join(out,'verification.json'),JSON.stringify(report,null,2));console.log(JSON.stringify(report));
}finally{if(browser)await browser.close();if(server){if(process.platform==='win32')spawnSync('taskkill',['/PID',String(server.pid),'/T','/F'],{stdio:'ignore'});else server.kill()}}})().catch(e=>{console.error(e);process.exitCode=1});
