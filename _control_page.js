// Mission Control JS
var esc=function(s){var d=document.createElement('div');d.textContent=s||'';return d.innerHTML};
var api=async function(p,o){var r=await fetch(p,o),d=await r.json().catch(function(){return{}});if(!r.ok)throw new Error(d.error||d.message||r.statusText);return d};

// ---------- Orchestrator Chat: persistent chatbot-style history ----------
// Messages live in localStorage (keyed per orchestration ticket) so the
// conversation survives refreshes and is never wiped by the 5s poll.
var CHAT={iid:null,msgs:[]};
function chatKey(){return 'orchChat_v1_'+(CHAT.iid||'none');}
function chatSave(){try{localStorage.setItem(chatKey(),JSON.stringify(CHAT.msgs));}catch(e){}}
function chatLoadFor(iid){
  if(!iid||CHAT.iid===iid)return;
  CHAT.iid=iid;CHAT.msgs=[];
  try{var raw=localStorage.getItem(chatKey());if(raw){var d=JSON.parse(raw);if(d&&Array.isArray(d))CHAT.msgs=d}}catch(e){}
}
function chatRender(){
  var h=document.getElementById('oh');if(!h)return;
  if(!CHAT.msgs.length){h.innerHTML='<span class=di>No messages yet. Ask the orchestrator — history persists across refreshes.</span>';return;}
  var out=CHAT.msgs.map(function(m){
    var icon,color;
    if(m.who==='you'){icon='You';color='var(--a)';}
    else if(m.who==='orch'){icon='Orchestrator';color='var(--g)';}
    else if(m.who==='pending'){icon='Orchestrator';color='var(--y)';}
    else{icon='System';color='var(--y)';}
    var ts=m.ts?new Date(m.ts).toLocaleTimeString():'';
    return '<div style="margin-bottom:8px;padding:6px 10px;background:var(--p2);border-radius:6px;font-size:12px;border-left:3px solid '+color+'">'
      +'<strong style="color:'+color+'">'+icon+'</strong>'+(ts?' <span class=di>'+ts+'</span>':'')
      +(m.who==='pending'?' <span class=di>typing…</span>':'')
      +'<div style="white-space:pre-wrap;word-break:break-word;margin-top:3px;line-height:1.4">'+esc(m.body)+'</div></div>';
  }).join('');
  h.innerHTML=out;
  h.scrollTop=h.scrollHeight;
}
function chatAdd(who,body){
  CHAT.msgs.push({who:who,body:String(body),ts:Date.now()});
  chatSave();chatRender();
}
function chatReplacePending(text){
  for(var i=CHAT.msgs.length-1;i>=0;i--){
    if(CHAT.msgs[i].who==='pending'){
      CHAT.msgs[i]={who:'orch',body:String(text),ts:Date.now()};
      chatSave();chatRender();return;
    }
  }
  chatAdd('orch',text);
}
function chatClear(){CHAT.msgs=[];try{localStorage.removeItem(chatKey());}catch(e){}chatRender();}
function chatFromComment(c){
  var b=c&&c.body?String(c.body):'';
  if(!b)return null;
  if(b.indexOf('## Progress')===0||b.indexOf('## Orchestrator review')===0||b.indexOf('## Review feedback')===0)return null;
  var t=c.created?Date.parse(c.created):null;
  if(b.indexOf('## Orchestrator Chat')>-1){
    var said='';var resp='';
    if(b.indexOf('**You said:**')>-1){said=b.split('**You said:**')[1].split('**Response:**')[0].replace(/[\r\n]+$/,'').trim();}
    if(b.indexOf('**Response:**')>-1){resp=b.split('**Response:**').pop().replace(/\s*---\s*$/,'').trim();}
    return {both:true,said:said,resp:resp,ts:t};
  }
  if(b.indexOf('User Guidance')===0||b.indexOf('## User Guidance')===0){
    var g=b.replace(/^#{0,2}\s*User Guidance\s*/i,'').replace(/\s*---\s*$/,'').trim();
    return {both:false,said:g,resp:'',ts:t};
  }
  return {both:false,said:b.trim(),resp:'',ts:t};
}
function chatMergeServer(o){
  if(!o||!o.has_ticket)return;
  chatLoadFor(o.ticket.iid);
  var seen={};CHAT.msgs.forEach(function(m){seen[m.body]=true;});
  var added=false;
  (o.comments||[]).forEach(function(c){
    var m=chatFromComment(c);
    if(!m)return;
    var items=[];
    if(m.both){
      if(m.said&&!seen[m.said])items.push({who:'you',body:m.said});
      if(m.resp&&!seen[m.resp])items.push({who:'orch',body:m.resp});
    }else{
      if(m.said&&!seen[m.said])items.push({who:'you',body:m.said});
    }
    items.forEach(function(it){
      CHAT.msgs.push({who:it.who,body:it.body,ts:m.ts||Date.now()});
      seen[it.body]=true;added=true;
    });
  });
  if(added){CHAT.msgs.sort(function(a,b){return (a.ts||0)-(b.ts||0);});chatSave();chatRender();}
}
function chatStatus(o){
  var h=document.getElementById('oh');if(!h)return;
  if(o&&o.has_ticket)return;
  if(!CHAT.msgs.length)h.innerHTML='<span class=di>No active orchestration. Start a build first.</span>';
}
function ro(o){chatMergeServer(o);chatStatus(o);}
// ---------- Main UI ----------
var rf=async function(){try{var c=await api('/api/control'),s=c.supervisor||{},b=s.status==='done'?'bgg':s.status==='stopped'?'bgr':s.running?'bgy':'bg';document.getElementById('sb').className='b '+b;document.getElementById('st').textContent=(s.running?'running':'stopped')+(s.paused?' PAUSED':'')+' '+s.status;var tx=c.tickets||[],co={todo:0,in_progress:0,done:0,blocked:0};tx.forEach(function(t){co[t.state]=(co[t.state]||0)+1});document.getElementById('cT').textContent=(co.todo+co.in_progress)||0;document.getElementById('cD').textContent=co.done||0;document.getElementById('cB').textContent=co.blocked||0;document.getElementById('cP').textContent=(c.prs||[]).length;rt(tx);rp(c.prs||[]);ro(c.orchestration||{});document.getElementById('lg').textContent=c.log||'(no log)';document.getElementById('pb').textContent=s.paused?'Start':'Pause'}catch(e){document.getElementById('st').textContent='Error: '+e.message}};
var bs=function(s){var c=s==='done'?'bgg':s==='blocked'?'bgr':s==='in_progress'?'bgy':'bg';return '<span class="b '+c+'">'+esc(s)+'</span>'};
var rt=function(t){var h='';if(t.length){t.forEach(function(x){h+='<tr><td><a href="'+esc(x.html_url)+'" target="_blank">#'+x.iid+'</a></td><td>'+esc(x.title)+'</td><td>'+(x.worker?'<span class="b bg">'+esc(x.worker)+'</span>':'')+'</td><td>'+bs(x.state)+'</td><td><button onclick="cm('+x.iid+')">Comment</button></td></tr>'})}else{h='<tr><td colspan="5" class="di">No open tickets</td></tr>'};document.getElementById('tx').innerHTML=h};
var rp=function(p){var h='';if(p.length){p.forEach(function(x){var m=x.mergeable===true?'<span class="b bgg">ok</span>':x.mergeable===false?'<span class="b bgr">conflict</span>':'<span class="b bg">?</span>';h+='<tr><td><a href="'+esc(x.html_url)+'" target="_blank">#'+x.number+'</a></td><td>'+esc(x.title)+'</td><td class="m">'+esc(x.branch)+'</td><td>'+m+'</td><td class="r"><button class="pri" onclick="mp('+x.number+')">Merge</button><button class="dan" onclick="cp('+x.number+')">Decline</button></td></tr>'})}else{h='<tr><td colspan="5" class="di">No open PRs</td></tr>'};document.getElementById('pr').innerHTML=h};
var sg=async function(){var m=document.getElementById('og').value.trim();if(!m){alert('Message required');return}chatAdd('you',m);chatAdd('pending','');try{var r=await api('/api/orchestration/talk',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message:m})});chatReplacePending((r&&r.reply)?r.reply:'(no response)');}catch(e){chatReplacePending('Error: '+e.message)}document.getElementById('og').value='';try{var o=await api('/api/orchestration');chatMergeServer(o);}catch(e2){}};
var sb_=async function(){try{var r=await api('/api/start',{method:'POST'});alert(r.message);rf()}catch(e){alert(e.message)}};
var tp=async function(){var p=document.getElementById('pb').textContent==='Pause';try{await api('/api/pause',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paused:p})});rf()}catch(e){alert(e.message)}};
var ct=async function(){var t=document.getElementById('nt').value.trim(),d=document.getElementById('nd').value.trim(),w=document.getElementById('nw').value;if(!t){alert('Title required');return}try{await api('/api/tickets',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:t,description:d,worker:w})});document.getElementById('nt').value='';document.getElementById('nd').value='';alert('Created');rf()}catch(e){alert(e.message)}};
var cm=async function(i){var b=prompt('Comment on ticket #'+i+':');if(!b)return;try{await api('/api/tickets/'+i+'/comment',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({body:b})});alert('Posted');rf()}catch(e){alert(e.message)}};
var mp=async function(n){if(!confirm('Merge PR #'+n+'?'))return;try{await api('/api/prs/'+n+'/merge',{method:'POST'});alert('Merged');rf()}catch(e){alert(e.message)}};
var cp=async function(n){if(!confirm('Close PR #'+n+'?'))return;try{await api('/api/prs/'+n+'/close',{method:'POST'});alert('Closed');rf()}catch(e){alert(e.message)}};
var lr=async function(){try{var r=await api('/api/requirements');var s=document.getElementById('rf');s.innerHTML=r.files.map(function(f){return '<option>'+esc(f)+'</option>'}).join('');s.value=r.current||'';document.getElementById('rc').value=r.content||''}catch(e){alert(e.message)}};
var sr=async function(){try{await api('/api/requirements',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:document.getElementById('rf').value,content:document.getElementById('rc').value})});alert('Saved.')}catch(e){alert(e.message)}};
var rst=async function(){
  if(!confirm('COMPLETE RESTART - this will close ALL open tickets, delete ALL worker branches, and stop any running build. This is final. Continue?')){return;}
  if(!confirm('Last warning: this wipes the current work board. Fresh start only. Type the confirmation by clicking OK.')){return;}
  try{var r=await api('/api/restart',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirm:'RESTART-ME-NOW'})});alert(r.message||'Restart complete');rf();}catch(e){alert('Restart error: '+e.message);}
};
setInterval(rf,5000);rf();lr();