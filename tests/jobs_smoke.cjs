// Offline browser test. The only bridge is the in-memory double below.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const path=require('node:path');
const fs=require('node:fs');
const folder=path.resolve(__dirname,'../views/dashboard');
const schema=JSON.parse(fs.readFileSync(path.join(folder,'../../_conf_schema.json'),'utf-8'));
const settings=Object.fromEntries(Object.entries(schema).filter(([,v])=>!v.secret).map(([k,v])=>[k,v.default]));
(async()=>{
 const browser=await chromium.launch({channel:'msedge',headless:true});
 try {
  const page=await browser.newPage({viewport:{width:1280,height:960}});
  page.setDefaultTimeout(4500);
  const errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/*',route=>{
   const name=path.basename(new URL(route.request().url()).pathname)||'index.html';
   if(!['index.html','app.js','gallery.js','jobs.js','style.css','logo.png'].includes(name))return route.abort();
   return route.fulfill({path:path.join(folder,name),contentType:name==='logo.png'?'image/png':name.endsWith('.js')?'text/javascript':name.endsWith('.css')?'text/css':'text/html'});
  });
  await page.addInitScript(settings=>{
   const now=Date.now()/1000;
   const jobs=['running','queued','queued','done','failed'].map((state,i)=>({
    id:51-i,state,nickname:['小舟','小鱼','小鹿','月白','阿圆'][i],group:'123',action:i===2?'edit':'create',
    original:['帮我画一只在雨天窗边看书的橘猫','来一张日落时分的贺卡','把背景换成海边','设计一套苹果包装','画一幅水彩田野'][i],
    created:now-85,started:state==='queued'?null:now-43,ended:i>2?now-4:null,prompt:'<img src=x onerror=alert()> 测试',backend:'codex'}));
   const state={account:{status:'logged_in',message:'已登录'},settings,active_tasks:0,login_pending:false,busy:false,openai_key_configured:false};
   const result={jobs,paused:false,stats:{done:8,failed:1},page:1,pages:1};
   window.ops=[];
   window.AstrBotPluginView={ready:async()=>{},apiGet:async endpoint=>{
     if(endpoint==='dashboard/gallery')return {items:[],pages:1,total:0,page:1,enabled:true};
     return endpoint==='dashboard/jobs'?result:state;
   },apiPost:async (endpoint,body)=>{
     if(endpoint==='dashboard/refresh')return state;
     if(endpoint!=='dashboard/job-action')throw Error(endpoint);
     window.ops.push(body);
     if(body.action==='pause'||body.action==='resume')result.paused=body.action==='pause';
     return {ok:true};
   }};
  },settings);
  await page.goto('http://127.0.0.1:9911/index.html');
  assert.equal(await page.locator('img.brand-icon').evaluate(img=>img.naturalWidth),256);
  await page.locator('#open-jobs').click();
  await page.locator('#job-running .job-row').waitFor();
  assert.equal(await page.locator('#job-waiting .job-row').count(),2);
  assert.equal(await page.locator('#workspace').isVisible(),false);
  if(process.env.PREVIEW_PATH)await page.screenshot({path:process.env.PREVIEW_PATH});
  await page.locator('#job-running').getByText('详情').click();
  assert.equal(await page.locator('#job-details img').count(),0);
  await page.locator('#job-close').click();
  await page.locator('#jobs-toggle').click();
  await page.getByText('恢复队列').click();
  await page.locator('#job-waiting').getByText('置顶').last().click();
  await page.locator('#job-running').getByText('停止').click();
  await page.locator('#job-back').click();
  for(const target of ['#job-running .danger-text','#job-waiting .danger-text','#jobs-clear','#jobs-stop','#job-history button:text("重试")']){
    await page.locator(target).first().click();
    await page.locator('#job-proceed').click();
  }
  const ops=await page.evaluate(()=>window.ops);
  assert.deepEqual(ops.map(x=>x.action),['pause','resume','first','cancel','cancel','clear','stop_all','retry']);
  assert.equal(ops[3].id,51);
  assert(ops.slice(3).every(x=>x.confirm));
  await page.setViewportSize({width:390,height:810});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'mobile overflow');
  await page.locator('#open-gallery').click();
  assert.equal(await page.locator('#jobs').isVisible(),false);
  await page.locator('#open-workspace').click();
  assert.equal(await page.locator('#vision_enabled').isChecked(),true);
  assert.deepEqual(errors,[]);
  console.log('PASS: desktop/mobile, details, safe rendering, task controls, confirmation, gallery, settings.');
 } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
