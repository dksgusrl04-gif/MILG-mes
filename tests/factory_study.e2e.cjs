const {chromium}=require('playwright'), assert=require('node:assert/strict'), fs=require('node:fs');
(async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
 const page=await browser.newPage({viewport:{width:1366,height:930}}), errors=[];
 const base=process.argv[2]||'http://127.0.0.1:8798/';
 page.setDefaultTimeout(12000);
 page.on('pageerror',e=>errors.push(e.message));
 await page.goto(base);
 page.on('request',r=>{if(r.method()!=='GET')errors.push(r.url())});
 assert.equal(await page.locator('a[href="./study.html"]').count(),1);
 await page.goto(base+'study.html');
 await page.waitForSelector('#reading strong');
 const snap=async name=>{if(process.env.LAB_SHOTS) await page.screenshot({path:process.env.LAB_SHOTS+'/'+name+'.png'})};
 await snap('nasa');
 const output=await page.evaluate(()=>{
  let n=0,runs=0;
  for(const m of ['1','2'])for(const z of ['0.75','1.5'])for(const f of ['0.25','0.5']){
   document.querySelector('#material').value=m;
   document.querySelector('#feed').value=f;
   document.querySelector('#depth').value=z;
   document.querySelector('#depth').dispatchEvent(new Event('change'));
   for(const t of Array.from(document.querySelector('#tool').options)){
    document.querySelector('#tool').value=t.value;
    n++;
    for(const g of ['0','1','2']){
     document.querySelector('#gain').value=g;
     document.querySelector('#gain').dispatchEvent(new Event('change'));
     if(document.querySelector('#comparison').innerText.includes('NaN'))throw Error('invalid comparison');
     if(g==='1')runs+=Number(document.querySelector('#comparison td:nth-child(2)').innerText);
    }
   }
  }
  return {n,runs};
 });
 assert.deepEqual(output,{n:16,runs:145});
 await page.click('#stiehl');
 for(const machine of ['M1','M2','M3']){
  await page.selectOption('#machine',machine);
  for(const period of ['0.9','0.95','0.98','1'])await page.selectOption('#period',period);
 }
 await snap('stiehl');
 const [dl]=await Promise.all([page.waitForEvent('download'),page.click('#save')]);
 const result=JSON.parse(fs.readFileSync(await dl.path()));
 assert.equal(result.research_only,true);assert.equal(result.settings.machine,'M3');
 assert.deepEqual([result.reference.fn,result.candidate.fn,result.candidate.fp],[14,0,4]);
 await page.selectOption('#policy','confirm');
 await page.locator('#advice').filter({hasText:'오경보를 줄였습니다'}).waitFor();
 const [confirmed]=await Promise.all([page.waitForEvent('download'),page.click('#save')]);
 const pair=JSON.parse(fs.readFileSync(await confirmed.path()));
 assert.deepEqual([pair.reference.fp,pair.candidate.fp,pair.reference.hit,pair.candidate.hit],[4,0,97,97]);
 assert.equal(pair.settings.policy,'confirm');
 await page.click('#preview');
 const widget=page.locator('#replay');
 await widget.locator('#comparison').filter({hasText:'보정 전 경보 → 보정 후 무경보'}).waitFor();
 assert.equal(await widget.evaluate(e=>getComputedStyle(e).position),'fixed');
 assert.equal(await widget.locator('.actions').isVisible(),false);
 await widget.locator('#close').click();
 await page.click('#next');
 assert.equal(await widget.isVisible(),false);
 await page.selectOption('#period','0.9');
 assert.equal(await page.locator('#preview').isVisible(),false);
 for(const machine of ['M1','M2','M3']){
  await page.selectOption('#machine',machine);
  for(const key of ['clock','confirm','original']){
   await page.selectOption('#policy',key);
   for(const val of ['0.9','1']){
    await page.selectOption('#period',val);
    const valid=await page.evaluate(()=>rows.every(r=>r.vb<limit||!r.ref||r.trial));
    assert(valid);
   }
  }
 }
 await page.selectOption('#policy','confirm');
 await snap('confirmed');
 await page.click('#diff');await page.click('#next');
 await page.click('#reset');
 for(const width of [375,320,768]){
  await page.setViewportSize({width,height:820});
  for(const mode of ['nasa','stiehl']){
   await page.click('#'+mode);await page.waitForTimeout(80);
   const w=await page.evaluate(()=>document.documentElement.scrollWidth);
   if(width===375)await snap(mode+'-mobile');
   assert(w<=width,mode+' '+width+' overflow '+w);
  }
 }
 assert.deepEqual(errors,[]);console.log('PASS',base,output);
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
