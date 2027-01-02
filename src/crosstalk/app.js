const NAME={you:'You',codex:'Codex',claude:'Claude',script:'Script',qwen:'Qwen (local)'};
const feedEl=document.getElementById('feed'),jump=document.getElementById('jump');
let follow=true,lastSig='';const opened=new Set();
addEventListener('scroll',()=>{if(feedEl.hidden)return;follow=innerHeight+scrollY>=document.body.scrollHeight-80;jump.style.display=follow?'none':'block';});
jump.onclick=()=>scrollTo(0,document.body.scrollHeight);
['show-work','only-handoffs','hours','compact'].forEach(id=>document.getElementById(id).addEventListener('change',()=>{lastSig='';tick();}));
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const tm=t=>new Date(t*1000).toLocaleTimeString([], {hour:'numeric',minute:'2-digit'});
const day=t=>new Date(t*1000).toLocaleDateString([], {weekday:'long',month:'short',day:'numeric'});
function render(d){
 const work=document.getElementById('show-work').checked,only=document.getElementById('only-handoffs').checked,
  comp=document.getElementById('compact').checked,
  cut=d.now-(+document.getElementById('hours').value)*3600;
 let ev=d.events.filter(e=>e.at>=cut);
 if(only)ev=ev.filter(e=>e.kind==='say'&&((e.frm==='codex'&&e.to==='claude')||(e.frm==='claude'&&e.to==='codex')));
 else if(!work)ev=ev.filter(e=>e.kind!=='work');
 const sig=d.rev+':'+ev.length+':'+(ev.length?ev[ev.length-1].at:0)+work+only+comp+ev.filter(e=>e.frm==='qwen').map(e=>e.at+e.text).join();
 if(sig===lastSig)return;lastSig=sig;
 let html='',lastDay='',runs=0;
 for(let i=0;i<ev.length;i++){const e=ev[i],dd=day(e.at);
  if(dd!==lastDay){html+=`<div class=day>${dd}</div>`;lastDay=dd;}
  if(e.kind==='work'){
   // collapse long runs of work steps
   let j=i;while(j+1<ev.length&&ev[j+1].kind==='work'&&ev[j+1].frm===e.frm)j++;
   const n=j-i+1,shown=ev.slice(Math.max(i,j-4),j+1);
   if(n>5)html+=`<div class="work from-${e.frm}"><span class=route>${NAME[e.frm]} working</span><span class=w>… ${n-5} earlier steps</span></div>`;
   for(const s of shown)html+=`<div class="work from-${s.frm}"><span class=route>${n<=5||s===shown[0]?NAME[s.frm]+' · '+tm(s.at):''}</span><span class=w title="${esc(s.text)}">${esc(s.text)}</span></div>`;
   i=j;continue;}
  if(comp&&e.c){const k=i;html+=`<div class="state from-${e.c.who} st-${e.c.state}" data-i=${k}><div class=route><span class=t>${tm(e.at)}</span></div><div><button class=sline aria-expanded=false title="Show the original text"><span class=ic>${esc(e.c.icon)}</span> <span${e.c.state==='running'?' class=live':''}>${esc(e.c.line)}</span></button><div class=orig hidden>${esc(e.text)}</div></div></div>`;continue;}
  const hand=(e.frm==='codex'&&e.to==='claude')||(e.frm==='claude'&&e.to==='codex');
  const route=e.kind==='limit'?`${NAME[e.frm]} hit its limit`:`<span class=c-${e.frm}>${NAME[e.frm]}</span> → <span class=c-${e.to}>${NAME[e.to]||''}</span>`;
  const long=e.text.length>700||e.text.split('\n').length>12;
  html+=`<div class="msg from-${e.frm} ${hand?'handoff':''} ${e.kind==='limit'?'limit':''}"><div class=route>${route}<span class=t>${tm(e.at)}</span></div><div class="bubble ${long?'long':''}">${esc(e.text).replace(/\*\*(.+?)\*\*/g,'<b>$1</b>').replace(/`([^`]+)`/g,'<code>$1</code>')}</div></div>`;}
 feedEl.innerHTML=html||'<p class=empty>Nothing in this time window yet.</p>';
 feedEl.querySelectorAll('.bubble.long').forEach(b=>b.onclick=()=>b.classList.toggle('long'));
 feedEl.querySelectorAll('.state').forEach(r=>{const b=r.querySelector('.sline'),o=r.querySelector('.orig'),ek=ev[+r.dataset.i],k=ek.at+':'+ek.frm+':'+ek.text.length;
  if(opened.has(k)){o.hidden=false;b.setAttribute('aria-expanded','true');}
  b.onclick=()=>{o.hidden=!o.hidden;b.setAttribute('aria-expanded',String(!o.hidden));o.hidden?opened.delete(k):opened.add(k);};});
 if(follow)scrollTo(0,document.body.scrollHeight);}
// Codex last-input context size: >=135k heavy, >=170k suggest checkpoint and rotate (mirrors tui.py)
const CONTEXT_HEAVY=135000,CONTEXT_ROTATE=170000;
function ctxBadge(tok){if(typeof tok!=='number'||!(tok>=CONTEXT_HEAVY))return {level:null,label:''};
 return tok>=CONTEXT_ROTATE?{level:'rotate',label:'very large context: checkpoint and rotate'}:{level:'heavy',label:'large context'};}
// Same words and timing as activity_verb() in tui.py
const VERBS='tinkering noodling percolating puzzling whittling brewing spelunking untangling pondering sleuthing conjuring tidying wrangling mulling simmering sketching rummaging calibrating finessing scheming polishing weaving fiddling distilling juggling'.split(' ');
function verb(who,now){let n=0;for(const c of who)n+=c.charCodeAt(0);return VERBS[(n*11+Math.floor(now/15)*7)%VERBS.length];}
const still=matchMedia('(prefers-reduced-motion:reduce)');
const dur=x=>{x=Math.max(0,Math.round(x));return x>=3600?`${Math.floor(x/3600)}h ${String(Math.floor(x%3600/60)).padStart(2,'0')}m`:x>=60?`${Math.floor(x/60)}m ${String(x%60).padStart(2,'0')}s`:`${x}s`;};
let last=null,gotAt=0;
// Runs every second between fetches so timers move; stops when the feed is offline.
function notes(){if(!last)return;const d=last,now=d.now+(performance.now()-gotAt)/1000;
 for(const w of ['codex','claude','qwen']){const s=d.status[w]||{},n=document.getElementById(w+'-note'),r=s.recent,tok=d.codex_context_tokens;
  n.className=s.since?'live':'';
  n.textContent=s.since?(still.matches?`· working ${dur(now-s.since)}`:`· ${dur(now-s.since)} ${verb(w,now)}…`)
   :r&&now-r.finished<=120?`· ${r.ok?'✓':'✗'} ${r.text}`
   :w==='codex'?(s.limited?'· out of tokens':tok?`· context ${Math.round(tok/1000)}k tokens/step`:''):'';}}
setInterval(notes,1000);
function status(d){last=d;gotAt=performance.now();for(const w of ['codex','claude','qwen']){const s=d.status[w]||{},el=document.getElementById('w-'+w);
  el.classList.toggle('active',s.active);el.classList.toggle('limited',s.limited&&!s.active);
  el.title=s.last?'last activity '+tm(s.last):'no activity';}
 document.getElementById('w-you').classList.toggle('active',d.status.you.active);
 const tok=d.codex_context_tokens,cs=d.status.codex,ls=d.status.claude,qs=d.status.qwen||{};notes();
 const cb=ctxBadge(tok),ce=document.getElementById('codex-ctx');ce.textContent=cb.label?'▲ '+cb.label:'';ce.className=cb.level||'';
 ce.title=cb.level?`Codex last input ${Math.round(tok/1000)}k tokens`:'';
 document.getElementById('w-codex').title=cs.doing||'';document.getElementById('w-claude').title=ls.doing||'';
 document.getElementById('w-qwen').title=qs.doing||(qs.recent?qs.recent.doing:'Local model calls made by Crosstalk');
 document.getElementById('updated').textContent='Updated '+new Date().toLocaleTimeString([], {hour:'numeric',minute:'2-digit',second:'2-digit'});}
let tickBusy=false;   // one request at a time: a slow response is never overtaken or starved
async function tick(){if(tickBusy)return;tickBusy=true;try{const d=await (await fetch('/feed',{cache:'no-store',signal:AbortSignal.timeout(30000)})).json();status(d);if(!feedEl.hidden)render(d);}catch(e){last=null;document.getElementById('updated').textContent='Feed offline: is crosstalk web still running?';}finally{tickBusy=false;}}
tick();setInterval(()=>{if(!document.hidden)tick();},4000);   // no polling in a hidden tab
document.addEventListener('visibilitychange',()=>{if(!document.hidden){tick();loadRetry();if(!winEl.hidden)loadWindows();}});
// ---------- Next workflow retry: saved scheduler state from /retry, same meanings as retry_rows() in tui.py ----------
// retry wording: pure, no page access
const RWHO={codex:'Codex',claude:'Claude',agy:'Antigravity',qwen:'Qwen (local)'},RPILLS=['codex','claude','qwen'];
const RBAD={
 'wake-not-running':'armed wake is not running',
 'wake-expired':'armed wake has expired',
 'wake-checkpoint-changed':'armed wake no longer matches its run',
 'wake-unverified':'armed wake could not be verified',
 'runs-unreadable':'wake records unreadable',
 'runs-truncated':'too many wake records, some not checked',
 'queue-unreadable':'queue state unreadable',
 'queue-truncated':'too many queue jobs, some not checked',
 'queue-job-invalid':'damaged queue job ignored',
 'queue-time-invalid':'queue job has an unusable time',
 'checks-unreadable':'queue check settings unreadable'};
function retryClock(t,now){const d=new Date(t*1000),n=new Date(now*1000),two=x=>String(x).padStart(2,'0'),
  days=Math.abs(Math.round((new Date(d).setHours(0,0,0,0)-new Date(n).setHours(0,0,0,0))/864e5)),
  wd=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'][d.getDay()],
  mo=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][d.getMonth()];
 return `${days?days<7?wd+' ':`${wd} ${two(d.getDate())} ${mo} `:''}${d.getHours()%12||12}:${two(d.getMinutes())} ${d.getHours()<12?'AM':'PM'}`;}
function retryLeft(x){const s=Math.max(0,Math.floor(x)),two=n=>String(n).padStart(2,'0');
 return s<60?`${s}s`:s<3600?`${Math.floor(s/60)}m ${two(s%60)}s`:s<86400?`${Math.floor(s/3600)}h ${two(Math.floor(s%3600/60))}m`
  :`${Math.floor(s/86400)}d ${two(Math.floor(s%86400/3600))}h`;}
// How often the queue looks, and when it last did. Never a guess at the next check.
function retryChecks(c,now){
 let t=c.state==='on'&&c.interval?'queue checks every '+retryLeft(c.interval).replace(/ 00[sm]$/,'')
  :({busy:'queue busy with a job',off:'queue checks off',stale:'queue checks stopped'})[c.state]||'';
 if(t&&c.last_check&&c.state!=='off')t+=` · last ${retryLeft(now-c.last_check).split(' ')[0]} ago`;
 return t;}
// One entry. Only a verified wake `wakes`; a queue time is always `after`.
function retryRow(e,c,now,label){
 const wakes=e.kind==='scheduled',re=e.kind==='recheck',known=e.at!=null,due=known&&e.at<=now,time=known&&!due?retryClock(e.at,now):'';
 const held=e.held?(c.state==='off'?'queue checks off':'queue checks stopped'):'';
 const verb=!known?(wakes?'wake':re?'queue looks again':'eligible')+', time unknown'
  :due?(wakes?'wake due now':'eligible now, waiting for the next queue check'):wakes?'wakes':re?'queue looks again after':'eligible after';
 const brief=!known?(wakes?'wake':re?'recheck':'eligible')+', time unknown':due?(wakes?'wake due now':'eligible now')
  :(wakes?'wakes ':re?'recheck after ':'eligible after ')+time;
 return {label,owner:e.owner,who:RWHO[e.owner]||'Paused run',queue:re&&!due,verb,time,left:time?'in '+retryLeft(e.at-now):'',held,
  reason:re?'reset unknown':e.reason,task:e.task||'',pill:`· ${brief}${held?' · '+held.slice(6):''}`};}
// r is a /retry payload, or null when it could not be fetched: nothing is counted from old data then.
function retryView(r,now){
 const v={show:true,rows:[],note:'',warn:false,checks:'',bad:'',badAll:'',pills:{}};
 if(!r){v.note='retry status offline';v.warn=true;return v;}
 const e=r.next,c=r.checks,absent=r.state==='absent';
 if(e){v.rows.push(retryRow(e,c,now,'Next retry'));
  Object.keys(RWHO).filter(a=>r.agents[a]&&a!==e.owner).map(a=>r.agents[a]).sort((x,y)=>(x.at??Infinity)-(y.at??Infinity)||0)
   .forEach(x=>v.rows.push(retryRow(x,c,now,'Also')));
  for(const a of RPILLS)if(r.agents[a])v.pills[a]=retryRow(r.agents[a],c,now,'').pill;}
 else if(r.state==='none')v.note='none pending';
 else if(!absent){v.note='unknown · queue state unreadable';v.warn=true;}
 // A wake does not depend on the queue, so queue checks being off says nothing about it.
 if(e?!e.held&&(e.kind!=='scheduled'||c.state==='on'||c.state==='busy'):r.state==='none')v.checks=retryChecks(c,now);
 const bad=r.problems.filter(p=>p.code!=='internal-error'&&(e||p.code!=='queue-unreadable')&&!(absent&&p.code==='checks-unreadable'))
  .map(p=>(RBAD[p.code]||'saved retry state has a problem')+(p.task?' · '+p.task:''));
 if(bad.length){v.bad=`! ${bad[0]}${bad.length>1?` · +${bad.length-1} more`:''}`;v.badAll=bad.join('\n');}
 v.show=!absent||!!e||!!v.bad;         // no queue and no wakes: only a problem is worth a line
 return v;}
// end retry wording
const rtEl=document.getElementById('retry-strip');
let rtData,rtAt=0,rtSig='';                                   // rtData: undefined before the first answer, null when offline
function drawRetry(){if(rtData===undefined)return;
 const v=retryView(rtData,rtData?rtData.now+(performance.now()-rtAt)/1000:0);
 rtEl.hidden=!v.show;
 for(const a of RPILLS){const n=document.getElementById(a+'-retry'),t=v.pills[a]||'';if(n.textContent!==t)n.textContent=t;}
 // Rebuild only when the wording changes, so a hover or selection survives the countdown.
 const sig=JSON.stringify([v.rows.map(r=>({...r,left:!!r.left})),v.note,!!v.checks,v.bad,v.badAll]);
 if(sig!==rtSig){rtSig=sig;rtEl.replaceChildren();
  const part=(row,cls,text)=>{const n=el('span',cls,text);row.append(n,' ');return n;};
  v.rows.forEach(r=>{const row=el('div','rt-row');part(row,'rt-k',r.label);part(row,'rt-w',r.who);
   part(row,r.queue?'sep':'',r.verb);if(r.time){part(row,'rt-time',r.time);part(row,'rt-left sep',r.left);}
   if(r.held)part(row,'rt-warn sep',r.held);if(r.reason)part(row,'rt-reason sep',r.reason);
   if(r.task)part(row,'rt-task sep',r.task).title=r.task;rtEl.appendChild(row);});
  if(v.note){const row=el('div',v.warn?'rt-off':'rt-none');if(rtData)part(row,'rt-k','Next retry');part(row,'',v.note);rtEl.appendChild(row);}
  if(v.checks)rtEl.appendChild(el('div','rt-checks'));
  if(v.bad)rtEl.appendChild(el('div','rt-bad',v.bad)).title=v.badAll;}
 rtEl.querySelectorAll('.rt-left').forEach((n,i)=>{n.textContent=v.rows.filter(r=>r.left)[i].left;});
 const ck=rtEl.querySelector('.rt-checks');if(ck)ck.textContent=v.checks;}
let retryBusy=false;
async function loadRetry(){if(retryBusy)return;retryBusy=true;
 try{const a=await fetch('/retry',{cache:'no-store',signal:AbortSignal.timeout(4000)});if(!a.ok)throw Error(a.status);
  const r=await a.json();retryView(r,r.now);rtData=r;rtAt=performance.now();}
 catch(e){rtData=null;}
 finally{retryBusy=false;}
 drawRetry();}
loadRetry();setInterval(()=>{if(!document.hidden)loadRetry();},5000);setInterval(drawRetry,1000);
// ---------- Windows view: built with DOM nodes and textContent only (no HTML from data) ----------
const WNAME={codex:'Codex',claude:'Claude',agy:'Antigravity'},WAGENTS=['codex','claude','agy'];
const winEl=document.getElementById('windows'),controls=document.querySelector('.controls');
let winTimer=null;
function el(tag,cls,text){const n=document.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=String(text);return n;}
const ago=(t,now)=>{if(t==null)return 'never observed';const s=Math.max(0,Math.round(now-t));
 return s<60?`observed ${s}s ago`:s<3600?`observed ${Math.floor(s/60)}m ago`:s<86400?`observed ${Math.floor(s/3600)}h ${Math.floor(s%3600/60)}m ago`:`observed ${Math.floor(s/86400)}d ago`;};
const when=t=>t==null?'unknown':new Date(t*1000).toLocaleString([], {weekday:'short',hour:'numeric',minute:'2-digit'});
const pct=v=>v==null?'—':`${Math.round(v)}%`;
const isWeekly=w=>w.start!=null&&w.reset!=null&&w.reset-w.start>12*3600;
function section(title){winEl.appendChild(el('h2',null,title));}
const carried=d=>el('span','muted carried',`Carried from ${d} (no goals set since)`);
function renderWindows(r){
 // keep the reader's place across the 60s refresh: page scroll, lane scroll and expanded history
 const y=scrollY,oldDet=winEl.querySelector('details.allwin'),oldBox=winEl.querySelector('.lanes'),
  wasOpen=!!(oldDet&&oldDet.open),lanesX=oldBox?oldBox.scrollLeft:null;
 winEl.replaceChildren();const now=r.now||Date.now()/1000;
 if(!r.available){const c=el('div','wcard');c.appendChild(el('p',null,'The windows report is not available yet.'));
  c.appendChild(el('p','muted','Quota readings are recorded quietly while the viewer or `crosstalk web` runs.'));winEl.appendChild(c);return;}
 section("Today's focus");
 const f=el('div','wcard');f.appendChild(el('div','focus',r.focus||'No focus set'));
 if(r.goals.length){const ul=el('ul','goals');r.goals.forEach(g=>ul.appendChild(el('li',null,g)));f.appendChild(ul);
  if(r.goals_from)f.appendChild(carried(r.goals_from));}
 else f.appendChild(el('span','muted','No daily goals recorded.'));
 if(r.handoff){const p=el('p','hand');p.appendChild(el('span','lbl','Latest handoff'));p.appendChild(document.createTextNode(r.handoff));f.appendChild(p);}
 winEl.appendChild(f);
 section('Last observed · % left');
 const grid=el('div','agents');
 for(const a of WAGENTS){const ws=r.windows.filter(w=>w.agent===a),five=ws.find(w=>!isWeekly(w)),wk=ws.find(isWeekly),cur=five||wk;
  const unavailable=!cur||cur.status==='unavailable';
  const c=el('div',`wcard acard from-${a}${unavailable?' na':''}`);c.appendChild(el('div','nm',WNAME[a]));
  if(unavailable){c.appendChild(el('div','pct','Unavailable'));c.appendChild(el('div','muted',cur?ago(cur.observed,now):'No reading recorded'));}
  else{c.appendChild(el('div','pct',pct(cur.left)));const m=el('div','meter'),i=el('i');i.style.width=`${Math.max(0,Math.min(100,cur.left??0))}%`;m.appendChild(i);c.appendChild(m);
   c.appendChild(el('div','muted',`${five?'5h':'weekly'} · ${cur.status||'ok'} · resets ${when(cur.reset)}`));
   c.appendChild(el('div','muted',ago(cur.observed,now)));
   if(five&&wk)c.appendChild(el('div','muted',`weekly ${pct(wk.left)} left · resets ${when(wk.reset)}`));}
  grid.appendChild(c);}
 winEl.appendChild(grid);
 section('5-hour windows · last 24 hours');
 const span=24*3600,t0=now-span,box=el('div','wcard lanes'),inner=el('div','lanes-in');
 for(const a of WAGENTS){const lane=el('div',`lane from-${a}`);lane.appendChild(el('div','nm',WNAME[a]));const tr=el('div','track');
  const ws=r.windows.filter(w=>w.agent===a&&!isWeekly(w)&&w.start!=null&&(w.reset??w.start+5*3600)>t0);
  if(!ws.length){const e=el('span','muted',a==='agy'?'unavailable':'no windows recorded');e.style.cssText='position:absolute;left:10px;top:7px';tr.appendChild(e);}
  for(const w of ws){const s=Math.max(w.start,t0),e=Math.min(w.reset??w.start+5*3600,now+5*3600),L=(s-t0)/(span+5*3600)*100,W=Math.max(.4,(e-s)/(span+5*3600)*100);
   const b=el('div','blk'+(w.left!=null&&w.left<=10?' low':''));b.style.left=L+'%';b.style.width=W+'%';
   const fill=el('i');fill.style.height=`${Math.max(0,Math.min(100,w.left??0))}%`;b.appendChild(fill);b.appendChild(el('span',null,pct(w.left)));
   b.title=`${WNAME[a]} · ${when(w.start)} → ${when(w.reset)} · ${pct(w.left)} left · ${w.status||''} · ${ago(w.observed,now)}`;tr.appendChild(b);}
  lane.appendChild(tr);inner.appendChild(lane);}
 const ax=el('div','axis');ax.appendChild(el('span'));const tk=el('div');
 for(let k=0;k<=4;k++)tk.appendChild(el('span',null,new Date((t0+k*(span+5*3600)/4)*1000).toLocaleTimeString([], {hour:'numeric'})));
 ax.appendChild(tk);inner.appendChild(ax);box.appendChild(inner);
 box.appendChild(el('div','muted','Each block is one window, placed at its start; the fill shows the % left when last observed.'));winEl.appendChild(box);box.scrollLeft=lanesX??box.scrollWidth;
 section('Sessions · outcomes and handoffs');
 if(!r.sessions.length)winEl.appendChild(el('p','muted','No sessions recorded yet.'));
 for(const s of r.sessions){const c=el('div','wcard sess'),w=el('div','when');
  w.appendChild(el('span',null,`${when(s.start)} → ${s.end==null?'ongoing':when(s.end)}`));
  s.agents.forEach(a=>{const ch=el('span',`chip from-${a}`,WNAME[a]||a);w.appendChild(ch);});
  if(s.partial){const ch=el('span','chip partial','Partial span');ch.title='Only the part of this window not already covered by another session';w.appendChild(ch);}
  c.appendChild(w);
  if(s.focus)c.appendChild(el('div','focus',s.focus));
  if(s.summary){const p=el('p');p.appendChild(el('span','lbl','Outcome'));p.appendChild(document.createTextNode(s.summary));c.appendChild(p);}
  if(s.handoff){const p=el('p','hand');p.appendChild(el('span','lbl','Handoff'));p.appendChild(document.createTextNode(s.handoff));c.appendChild(p);}
  if(s.goals.length){const ul=el('ul','goals');s.goals.forEach(g=>ul.appendChild(el('li',null,g)));c.appendChild(ul);
   if(s.goals_from)c.appendChild(carried(s.goals_from));}
  winEl.appendChild(c);}
 const det=el('details','wcard allwin');det.open=wasOpen;det.style.marginTop='18px';det.appendChild(el('summary',null,`All recorded windows (${r.windows.length})`));
 const tb=el('table','wt'),hr=el('tr');['Agent','Start','Reset','% left','Status','Observed'].forEach(h=>hr.appendChild(el('th',null,h)));tb.appendChild(hr);
 for(const w of r.windows.slice(0,200)){const tr=el('tr');[WNAME[w.agent]||w.agent,when(w.start),when(w.reset),pct(w.left),w.status,ago(w.observed,now)].forEach(v=>tr.appendChild(el('td',null,v)));tb.appendChild(tr);}
 const sc=el('div');sc.style.overflowX='auto';sc.appendChild(tb);det.appendChild(sc);winEl.appendChild(det);
 if(scrollY!==y)scrollTo(0,y);}
let winBusy=false;
async function loadWindows(){if(winBusy)return;winBusy=true;try{const r=await (await fetch('/windows',{cache:'no-store',signal:AbortSignal.timeout(30000)})).json();renderWindows(r);}
 catch(e){winEl.replaceChildren(el('p','empty','Windows report offline: is crosstalk web still running?'));}
 finally{winBusy=false;}}
function route(){const w=location.hash==='#windows';winEl.hidden=!w;feedEl.hidden=w;controls.hidden=w;if(w)jump.style.display='none';
 for(const [id,on] of [['nav-windows',w],['nav-log',!w]]){const n=document.getElementById(id);if(on)n.setAttribute('aria-current','page');else n.removeAttribute('aria-current');}
 clearInterval(winTimer);winTimer=null;
 if(w){loadWindows();winTimer=setInterval(()=>{if(!document.hidden)loadWindows();},60000);scrollTo(0,0);}else{lastSig='';tick();}}
addEventListener('hashchange',route);
addEventListener('keydown',e=>{if(e.metaKey||e.ctrlKey||e.altKey||/^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName))return;
 if(e.key==='w'||e.key==='W'){location.hash=location.hash==='#windows'?'#log':'#windows';}else if(e.key==='Escape'&&location.hash==='#windows')location.hash='#log';});
route();
