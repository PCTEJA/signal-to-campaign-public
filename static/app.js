let state, campaign, active = 'linkedin', dirty = false;
const $ = id => document.getElementById(id);
const escapeText = value => String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function notify(text, error = false) { $('message').textContent = text; $('message').className = error ? 'error' : ''; }
async function api(path, data) {
  const response = await fetch(path, data ? {method:'POST', headers:{'Content-Type':'application/json','X-CSRF-Token':state.token}, body:JSON.stringify(data)} : {});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || 'Request failed');
  return result;
}
function briefChanged() {
  const b = state.briefs.find(b => b.brief_id === $('brief').value);
  for (const [id,key] of [['idea','idea'],['audience','audience'],['goal','goal'],['cta','CTA'],['url','cta_url']]) $(id).value = b[key];
}
function history() {
  $('history').replaceChildren();
  for (const c of state.campaigns.slice(0,12)) {
    const button = document.createElement('button'); button.textContent = `${c.brief.idea} · ${c.status}`;
    button.onclick = () => load(c.id); $('history').append(button);
  }
}
async function load(id) {
  try { campaign = await api('/api/campaign?id='+encodeURIComponent(id)); render(); await extras(); } catch(e) { notify(e.message,true); }
}
function editor() {
  const output = campaign.outputs[active];
  $('tabs').replaceChildren();
  for (const platform of Object.keys(campaign.outputs)) {
    const button = document.createElement('button'); button.textContent = platform === 'x' ? 'X / thread' : platform[0].toUpperCase()+platform.slice(1);
    button.setAttribute('role','tab'); button.setAttribute('aria-selected',String(active === platform));
    button.className = active === platform ? 'selected' : '';
    button.onclick = () => { collect(); active = platform; editor(); }; $('tabs').append(button);
  }
  $('editor').replaceChildren();
  const label = document.createElement('label'); label.textContent = active === 'x' ? 'Thread posts (separate with a blank line)' : 'Post copy';
  const textarea = document.createElement('textarea'); textarea.id = 'post-text'; textarea.value = output.text; label.append(textarea); $('editor').append(label);
  textarea.oninput = () => { dirty=true; $('count').textContent = `${textarea.value.length} characters · Unsaved edits`; };
  (output.slides || []).forEach((slide,index) => {
    const row = document.createElement('div'); row.className='slide-edit';
    const title = document.createElement('input'); title.value=slide.title; title.id=`slide-title-${index}`; title.setAttribute('aria-label',`Slide ${index+1} title`);
    const body = document.createElement('textarea'); body.value=slide.body; body.id=`slide-body-${index}`; body.setAttribute('aria-label',`Slide ${index+1} body`); title.oninput=body.oninput=()=>{dirty=true;}; row.append(title,body); $('editor').append(row);
  });
  $('assets').replaceChildren();
  if (active === 'instagram') campaign.assets.forEach(asset => { const img=document.createElement('img'); img.src=`/api/asset?id=${campaign.id}&asset=${asset.asset_id}`; img.alt=asset.filename; $('assets').append(img); });
  $('count').textContent = `${output.text.length} characters · Version ${campaign.version}`;
  $('checks').innerHTML = Object.entries(campaign.checks[active]).filter(([k])=>k!=='pass').map(([k,v])=>`<span class="check ${v?'':'bad'}">${v?'✓':'!'} ${escapeText(k.replaceAll('_',' '))}</span>`).join('');
}
function collect() {
  if (!campaign || !$('post-text')) return;
  const output = campaign.outputs[active]; output.text=$('post-text').value;
  if(active==='x') output.segments=output.text.split(/\n\s*\n/).filter(Boolean);
  (output.slides || []).forEach((slide,index)=>{slide.title=$(`slide-title-${index}`).value;slide.body=$(`slide-body-${index}`).value;});
}
function render() {
  dirty=false;
  $('workspace').hidden=false; $('source-reviewed').checked=false;
  $('campaign-state').textContent=`${campaign.status.toUpperCase()} · v${campaign.version}`;
  $('angles').innerHTML=campaign.opportunities.angles.slice(0,3).map((a,i)=>`<article class="angle"><span class="small muted">ANGLE 0${i+1}</span><h3>${escapeText(a.theme)}</h3><div class="score">${(a.score*100).toFixed(1)} <span class="small">/ 100</span></div><p>Relevance ${a.R.toFixed(2)} · Frequency ${a.D.toFixed(2)}<br>Coverage ${a.C.toFixed(2)} · Freshness ${a.F.toFixed(2)}</p><p>${escapeText(a.examples[0])}</p></article>`).join('');
  $('angle-note').textContent=campaign.opportunities.reason || campaign.opportunities.limitation;
  $('evidence').innerHTML=`<article><strong>Approved facts</strong><p>${Object.values(campaign.facts).map(escapeText).join('<br>')}</p></article>`+campaign.evidence.map(e=>`<article><span class="source-id">${escapeText(e.source_id)}</span> · ${escapeText(e.type)} · ${escapeText(e.captured_at)}<p>${escapeText(e.text)}</p><p class="muted small">${escapeText(e.source_uri)} · ${escapeText(e.permission)}</p></article>`).join('');
  $('issues').innerHTML=campaign.issues.map(i=>`<p>${escapeText(i)}</p>`).join('');
  $('export').href='/api/export?id='+campaign.id;
  if(campaign.schedule) { const d=new Date(campaign.schedule); d.setMinutes(d.getMinutes()-d.getTimezoneOffset()); $('schedule-time').value=d.toISOString().slice(0,16); } else $('schedule-time').value='';
  editor();
  const i=state.campaigns.findIndex(c=>c.id===campaign.id); if(i<0) state.campaigns.unshift(campaign); else state.campaigns[i]=campaign; history();
}
async function extras(){ $('audit').textContent=JSON.stringify(await api('/api/audit?id='+campaign.id),null,2); $('metrics').textContent=JSON.stringify(await api('/api/metrics?id='+campaign.id),null,2); }
async function transition(action,data={}){
  if(!campaign) return;
  if(dirty && !(action==='edit' && data.outputs)) return notify('Save your content edits before continuing.',true);
  try { campaign=await api('/api/transition',{id:campaign.id,version:campaign.version,action,data});render();await extras();notify(`Campaign ${action} completed.`); } catch(e){notify(e.message,true);}
}
$('generate').onsubmit=async event=>{event.preventDefault();const button=$('generate-button');button.disabled=true;button.textContent='Building campaign…';notify('Retrieving evidence and preparing four channel drafts.');try{campaign=await api('/api/generate',{brief_id:$('brief').value,method:$('method').value,overrides:{idea:$('idea').value,audience:$('audience').value,goal:$('goal').value,CTA:$('cta').value,cta_url:$('url').value}});active='linkedin';render();await extras();notify('Draft ready. Review its evidence, copy, and carousel before approval.');$('workspace').scrollIntoView({behavior:'smooth'});}catch(e){notify(e.message,true);}finally{button.disabled=false;button.textContent='Build campaign ↗';}};
$('brief').onchange=briefChanged;
$('save').onclick=()=>{collect();transition('edit',{outputs:campaign.outputs});};
$('set-schedule').onclick=()=>{const value=$('schedule-time').value;if(!value)return notify('Choose a future schedule.',true);transition('edit',{schedule:new Date(value).toISOString()});};
$('validate').onclick=()=>transition('validate',{source_reviewed:$('source-reviewed').checked,note:$('review-note').value});
$('approve').onclick=()=>transition('approve');$('schedule').onclick=()=>transition('schedule');$('cancel').onclick=()=>transition('cancel');
$('new').onclick=()=>{$('workspace').hidden=true;campaign=null;window.scrollTo({top:0,behavior:'smooth'});notify('');};
$('import-metrics').onclick=async()=>{try{$('metrics').textContent=JSON.stringify(await api('/api/metrics',{id:campaign.id,records:JSON.parse($('metrics-input').value)}),null,2);notify('Metric observations imported.');}catch(e){notify(e.message,true);}};
async function init(){try{state=await api('/api/bootstrap');$('provider').textContent=state.provider;$('brief').innerHTML=state.briefs.map(b=>`<option value="${escapeText(b.brief_id)}">${escapeText(b.product_id+' / '+b.idea)}</option>`).join('');briefChanged();history();}catch(e){notify(e.message,true);}}
init();
