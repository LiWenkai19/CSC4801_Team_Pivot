const assert=require('node:assert/strict'), fs=require('node:fs/promises'),http=require('node:http'),path=require('node:path');
let chromium;
try { ({chromium}=require('playwright')); } catch { ({chromium}=require('playwright-core')); }
const [dist,apiPort,out]=process.argv.slice(2),records=[];
const server=http.createServer(async(req,res)=>{
 if(req.url.startsWith('/api/')){const p=http.request({host:'127.0.0.1',port:Number(apiPort),path:req.url,method:req.method,headers:req.headers},r=>{res.writeHead(r.statusCode,r.headers);r.pipe(res)});p.on('error',e=>{res.writeHead(502);res.end(e.message)});req.pipe(p);return}
 const file=req.url.startsWith('/assets/')?path.join(dist,'assets',path.basename(req.url.split('?')[0])):path.join(dist,'index.html');
 try{res.setHeader('Content-Type',file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':'text/html');res.end(await fs.readFile(file))}catch(e){res.writeHead(404);res.end(e.message)}
});
(async()=>{
 await new Promise(r=>server.listen(0,'127.0.0.1',r));const base='http://127.0.0.1:'+server.address().port;
 const browser=await chromium.launch({headless:true,...(process.env.BROWSER_EXECUTABLE?{executablePath:process.env.BROWSER_EXECUTABLE}:{})});let serial=0;
 async function api(ctx,method,url,data){
  const csrf=(await ctx.cookies(base)).find(c=>c.name==='csrf_token')?.value;
  const r=await ctx.request.fetch(base+'/api'+url,{method,data,headers:csrf?{'X-CSRF-Token':csrf}:{}});
  assert(r.ok(),method+' '+url+' '+r.status()+' '+await r.text());return r.status()===204?null:r.json();
 }
 async function actor(role='candidate',name='Candidate',skills=['python','sql']){
  const ctx=await browser.newContext();await ctx.addInitScript(()=>localStorage.setItem('skillmatch.language','en-US'));
  const email='batch-'+Date.now()+'-'+(++serial)+'@example.com',auth=await api(ctx,'POST','/users/register',{email,password:'synthetic-password',role});
  await api(ctx,'POST','/users/'+role+'/profile',role==='candidate'?{display_name:name,resume_text:'Private '+name,skills}:{company_name:name,company_description:'Company '+name});
  return {ctx,id:auth.user.id,email};
 }
 async function posting(owner,title='Original Job'){return api(owner.ctx,'POST','/employer/jobs',{title,description:'Original description',required_skills:['python','sql']})}
 async function application(candidate,owner,job){
  const a=await api(candidate.ctx,'POST','/candidate/jobs/'+job.id+'/applications',{});
  await api(owner.ctx,'PATCH','/employer/applications/'+a.application_id+'/status',{version:1,status:'Interviewing'});return a;
 }
 async function run(name,fn){try{await fn();records.push({name,passed:true});console.log('PASS '+name)}catch(e){records.push({name,passed:false,error:e.stack});console.log('FAIL '+name+' '+e.message)}}
 const owner=await actor('employer','Owner'),a=await actor('candidate','Alpha'),b=await actor('candidate','Beta',['rust']);
 const job=await posting(owner),aa=await application(a,owner,job);await application(b,owner,job);
 const page=await owner.ctx.newPage();page.setDefaultTimeout(10000);await page.goto(base+'/employer/jobs/'+job.id);
 const card=page.locator('#application-'+aa.application_id),select=card.locator('select');await card.waitFor();
 await run('issue54-cancel-revert-resynchronize-save',async()=>{
  await select.selectOption('Rejected');await api(owner.ctx,'PATCH','/employer/applications/'+aa.application_id+'/status',{version:2,status:'Accepted'});
  page.once('dialog',d=>d.dismiss());await card.getByRole('button',{name:'Check for updates',exact:true}).click();await page.waitForLoadState('networkidle');
  assert((await card.locator('.status-chip').innerText()).includes('Interviewing'));assert.equal(await select.inputValue(),'Rejected');
  await select.selectOption('Interviewing');assert.equal(await select.inputValue(),'Interviewing');
  page.once('dialog',d=>d.accept());await card.getByRole('button',{name:'Check for updates',exact:true}).click();await page.waitForLoadState('networkidle');await page.waitForFunction(id=>document.querySelector('#application-'+id+' select')?.value==='Accepted',aa.application_id);assert.equal(await select.inputValue(),'Accepted');
  await select.selectOption('Pending');assert(await card.getByRole('button',{name:'Save Status',exact:true}).isEnabled());
  const changed=page.waitForResponse(r=>r.url().endsWith('/api/employer/applications/'+aa.application_id+'/status')&&r.request().method()==='PATCH');
  await card.getByRole('button',{name:'Save Status',exact:true}).click();assert.equal((await changed).status(),200);await page.waitForFunction(id=>document.querySelector('#application-'+id+' .status-chip')?.textContent.includes('Pending'),aa.application_id);
  assert.equal((await api(owner.ctx,'GET','/employer/jobs/'+job.id+'/applications')).find(r=>r.application_id===aa.application_id).status,'Pending');
 });
 await run('issue55-refresh-header-and-ranking',async()=>{
  await page.reload();await card.waitFor();await api(owner.ctx,'PATCH','/employer/jobs/'+job.id,{version:1,title:'Renamed Rust Role',description:'Rust description',required_skills:['rust']});
  await card.getByRole('button',{name:'Check for updates',exact:true}).click();await page.waitForLoadState('networkidle');
  assert(await page.getByRole('heading',{name:'Renamed Rust Role',exact:true}).isVisible());assert((await page.locator('.employer-job-skill-panel').innerText()).includes('Rust'));
  const first=page.locator('.employer-applicant-card').first();assert((await first.innerText()).includes('Beta'));assert((await first.locator('.employer-applicant-score').innerText()).includes('100'));
 });
 await run('issue55-failed-job-read-keeps-whole-snapshot',async()=>{
  const snapshot=()=>page.locator('.employer-applicant-card').evaluateAll(cards=>cards.map(c=>[c.querySelector('h3').textContent,c.querySelector('.employer-applicant-score').textContent,c.querySelector('.status-chip').textContent]));
  const before=await snapshot();
  await page.route('**/api/employer/jobs/'+job.id,route=>route.abort());await card.getByRole('button',{name:'Check for updates',exact:true}).click();await page.waitForLoadState('networkidle');
  assert.deepEqual(await snapshot(),before);await page.unroute('**/api/employer/jobs/'+job.id);
 });
 await run('issue57-booking-invalidates-sibling-choice',async()=>{
  const j2=await posting(owner,'Sibling'),a2=await application(a,owner,j2);
  const current=(await api(owner.ctx,'GET','/employer/jobs/'+job.id+'/applications')).find(r=>r.application_id===aa.application_id);
  if(current.status!=='Interviewing')await api(owner.ctx,'PATCH','/employer/applications/'+aa.application_id+'/status',{version:current.version,status:'Interviewing'});
  const slot=await api(owner.ctx,'POST','/employer/interview-slots',{starts_at:new Date(Date.now()+2*86400000).toISOString()});
  const cp=await a.ctx.newPage();await cp.goto(base+'/candidate/applications');
  const stacks=cp.locator('li.record-stack');await stacks.getByRole('button',{name:'Load Available Slots',exact:true}).first().waitFor();
  for(const button of await stacks.getByRole('button',{name:'Load Available Slots',exact:true}).all())await button.click();
  const s1=cp.locator('#slot-'+aa.application_id),s2=cp.locator('#slot-'+a2.application_id);
  await s1.selectOption(slot.id);await s2.selectOption(slot.id);
  const first=cp.locator('li.record-stack').filter({has:cp.locator('#slot-'+aa.application_id)});
  const second=cp.locator('li.record-stack').filter({has:cp.locator('#slot-'+a2.application_id)});
  await first.getByRole('button',{name:'Confirm Booking',exact:true}).click();await cp.waitForLoadState('networkidle');
  assert.equal(await second.locator('option[value="'+slot.id+'"]').count(),0);
  const confirm=second.getByRole('button',{name:'Confirm Booking',exact:true});assert((await confirm.count())===0 || !(await confirm.isEnabled()));
  assert.equal((await api(a.ctx,'GET','/candidate/applications')).filter(r=>r.booking?.slot_id===slot.id).length,1);await cp.close();
 });
 for(const role of ['candidate','employer'])await run('issue58-'+role+'-stale-account-write-refused',async()=>{
  const old=await actor(role,'Old owner'),ctx=old.ctx,p=await ctx.newPage(),route=role==='candidate'?'/candidate/profile':'/employer/company';
  await p.goto(base+route);await p.locator(role==='candidate'?'#resume':'#company-description').waitFor();
  await api(ctx,'POST','/users/register',{email:'switched-'+Date.now()+'-'+(++serial)+'@example.com',password:'synthetic-password',role});
  await api(ctx,'POST','/users/'+role+'/profile',role==='candidate'?{display_name:'New owner',resume_text:'New private resume',skills:['rust']}:{company_name:'New owner',company_description:'New company'});
  const tab2=await ctx.newPage();await tab2.goto(base+route);const before=await api(ctx,'GET',route);
  await p.locator(role==='candidate'?'#resume':'#company-description').fill('Old owner draft');
  const response=p.waitForResponse(r=>r.url().endsWith('/api'+route)&&r.request().method()==='PATCH');
  await p.getByRole('button',{name:role==='candidate'?'Save Profile':'Save Company Profile',exact:true}).click();const saved=await response;
  assert.equal(saved.status(),403);assert.equal(saved.request().headers()['x-expected-user-id'],old.id);assert.deepEqual(await api(ctx,'GET',route),before);await ctx.close();
 });
 await run('issue59-registration-linebreak-boundaries',async()=>{
  const ctx=await browser.newContext();for(const pw of ['abcd\nefgh1','abcd\refgh1','abcd\r\nefgh1']){
   const r=await ctx.request.post(base+'/api/users/register',{data:{email:'lf-'+(++serial)+'-'+Date.now()+'@example.com',password:pw,role:'candidate'}});assert.equal(r.status(),422);
  }await ctx.close();
 });
 for(const local of ['josé','ordinary'])await run('issue60-browser-login-'+local,async()=>{
  const ctx=await browser.newContext();await ctx.addInitScript(()=>localStorage.setItem('skillmatch.language','en-US'));
  const email=local+'-'+Date.now()+'@example.com',password='synthetic-password';
  await api(ctx,'POST','/users/register',{email,password,role:'candidate'});await api(ctx,'POST','/users/candidate/profile',{display_name:'Email control'});await api(ctx,'POST','/users/logout');
  const p=await ctx.newPage(),requests=[];p.on('request',r=>{if(r.url().endsWith('/api/users/login'))requests.push(r.postDataJSON())});
  await p.goto(base+'/login');await p.locator('#login-email').fill(email);await p.locator('#login-password').fill(password);
  await p.getByRole('button',{name:'Sign In',exact:true}).click();await p.waitForLoadState('networkidle');
  assert.equal(requests.length,1);assert.equal(requests[0].email,email);await p.waitForURL('**/navpage');assert.equal((await api(ctx,'GET','/users/me')).email,email);await ctx.close();
 });
 await browser.close();await new Promise(r=>server.close(r));await fs.writeFile(out,JSON.stringify(records,null,2));
 console.log(JSON.stringify({passed:records.filter(r=>r.passed).length,failed:records.filter(r=>!r.passed).length,records},null,2));if(records.some(r=>!r.passed))process.exitCode=1;
})().catch(async e=>{console.error(e);await fs.writeFile(out,JSON.stringify({fatal:e.stack}));process.exit(1)});
