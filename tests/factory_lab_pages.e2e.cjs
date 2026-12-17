const {chromium}=require('playwright'), assert=require('node:assert/strict'), fs=require('node:fs');
(async()=>{
 const chrome=await chromium.launch({channel:'chrome',headless:true});
 const base=process.argv[2]||'https://dksgusrl04-gif.github.io/MILG-mes/';
 try {
 const p=await chrome.newPage({viewport:{width:1366,height:920}}),errors=[],posts=[];
 p.setDefaultTimeout(12000);
 p.on('pageerror',e=>{console.error(e.message);errors.push(e.message)});
 p.on('request',r=>{if(r.method()!=='GET')posts.push(r.url())});
 p.on('response',r=>{if(r.status()>=400)console.error(r.status(),r.url())});
 await p.goto(base+'factory-lab/',{waitUntil:'domcontentloaded'});
 await p.waitForSelector('#workspace');
 await p.click('#next');assert.equal(await p.innerText('#index'),'34 / 72');assert.equal(await p.innerText('#score'),'0.9328');

 await p.click('#widget');await p.locator('#note').fill('simulation test');
 await p.locator('#investigate').click();await p.waitForSelector('#options');await p.locator('[aria-label="패널 닫기"]').click();
 await p.click('#defer');await p.locator('#audit').filter({hasText:'담당자 연기'}).waitFor();
 await p.click('[data-tab=compare]');assert.equal(await p.evaluate(()=>data.metrics.over),12);
 await p.click('#costedit');await p.fill('#f_setup','100000');await p.fill('#f_annual','200000');await p.fill('#f_loss','15000');await p.click('#settingsForm .primary');
 assert((await p.innerText('#gain')).includes('25,000원'));assert((await p.pdf({preferCSSPageSize:true})).length>10000);
 const [dl]=await Promise.all([p.waitForEvent('download'),p.click('#save')]);
 const report=JSON.parse(fs.readFileSync(await dl.path()));assert.equal(report.reviews[0].note,'simulation test');
 assert.equal(report.decisions[0].choice,'defer');assert.equal(report.economics.assisted.total,646000);
 await p.click('[data-tab=poc]');await p.click('nav [data-tab=monitor]');p.on('dialog',d=>d.accept());
 await p.selectOption('#mode','drift');await p.waitForSelector('#workspace');
 await p.locator('#seek').evaluate(el=>{el.value='26';el.dispatchEvent(new Event('input'))});
 assert((await p.innerText('#signalCheck')).includes('AC 대비 DC'));
 await p.click('#widget');await p.locator('#details').filter({hasText:'AC·DC 비율 변화'}).waitFor();
 await p.locator('[aria-label="패널 닫기"]').click();
 await p.click('nav [data-tab=compare]');await p.waitForSelector('#trialCard');
 assert((await p.innerText('#trialResult')).includes('80회'));
 await p.click('nav [data-tab=monitor]');
 await p.selectOption('#mode','offline');await p.waitForSelector('#workspace');
 await p.click('#next');assert.equal(await p.innerText('#state'),'판단 불가');assert(await p.isDisabled('#widget'));
 await p.selectOption('#mode','nasa');await p.waitForSelector('#workspace');assert.equal(await p.evaluate(()=>data.rows.length),167);
 for(const width of [390,768,1024,1280]){
  await p.setViewportSize({width,height:850}); for (const section of ['monitor','compare','poc']){
   await p.click('nav [data-tab='+section+']');const w=await p.evaluate(()=>document.documentElement.scrollWidth);assert(w<=width,section+' '+width+' '+w);
  }
 }
 if(process.env.CHECK_ALL==='1'||base.startsWith('http://127.')){
  const tests=JSON.parse(fs.readFileSync('docs/factory_benchmark.json'));
  const all=await p.evaluate(async configs=>{
    let results=[];
    for(const cfg of configs){
     const r=await simulation.run(cfg);results.push({config:cfg,fixed:r.fixed,metrics:r.metrics,model_sha256:r.model_sha256,threshold:r.threshold});
    }
    return results;
  },tests.map(t=>t.config));
  for(let i=0;i<tests.length;i++) assert.deepEqual(all[i],tests[i]);
  console.log('Matched',all.length)
 }
 assert.deepEqual(posts,[]);assert.deepEqual(errors,[]);
 console.log('PASS',base);
 await p.goto(base,{waitUntil:'domcontentloaded'});assert.equal(await p.locator('a[href="factory-lab/"]').count(),2);
 } finally{await chrome.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
