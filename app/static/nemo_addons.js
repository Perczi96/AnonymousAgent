/* nemo_addons.js — feature pack UI dla Anonymous Agent (Nemo)
   Lekka nakładka na app/ui.html. Nie nadpisuje żadnej istniejącej funkcji.
   Używa globalnych zmiennych/funkcji z ui.html:
     settings, sessionId, openSession, sendMessage, appendMessage,
     setBusy, setActivity, t(), pendingMsgs, renderQueue, busy,
     accessMode, modelName, thinkingLevel
   Obsługiwane zdarzenia SSE (przez window.NemoAddons.onEvent(ev, payload)):
     plan_update, approval_request, skill_used, status(fallback/compressing)
*/
(function(){
  'use strict';

  var doc = document;
  var win = window;

  var state = {
    plan: null,
    planEl: null,
    planPill: null,
    planKey: null,
    planDismissed: false,
    approvals: new Map(),
    presets: [],
    skills: [],
    skillsMenu: null,
    skillsHighlight: -1,
    ctxBar: null, ctxProg: null, ctxTxt: null, ctxHint: null,
    thinkingSel: null, thinkingNote: null,
    presetSelect: null,
    ctxTimer: null
  };

  // ---------------- helpers ----------------
  function $(sel){ return doc.querySelector(sel); }
  function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":"&#39;"}[c];
  }); }
  function fmtNum(n){ return Number(n||0).toLocaleString('pl-PL'); }
  function labelForLevel(l){
    var m = {auto:'Auto (domyślny dla modelu)', off:'Wyłączony', low:'Niski', medium:'Średni', high:'Wysoki', max:'Maksymalny'};
    return m[l] || l;
  }
  function fetchJSON(path, opts){
    opts = opts || {};
    opts.headers = opts.headers || {};
    if(opts.body && !opts.headers['Content-Type']) opts.headers['Content-Type'] = 'application/json';
    return fetch(path, opts).then(function(r){
      if(!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    });
  }
  function toast(msg, type){
    var el = doc.createElement('div');
    el.className = 'nemo-toast' + (type ? ' nemo-toast-' + type : '');
    el.textContent = msg;
    doc.body.appendChild(el);
    setTimeout(function(){
      el.style.opacity = '0';
      setTimeout(function(){ if(el.parentNode) el.parentNode.removeChild(el); }, 300);
    }, 2500);
  }
  // Main ui.html uses the shared toast helper for SSE/API errors and actions.
  win.toast = toast;
  function ensureEl(id, html, refEl, before){
    var el = doc.getElementById(id);
    if(el) return el;
    el = doc.createElement('div');
    el.id = id;
    el.innerHTML = html;
    if(refEl){
      if(before) refEl.parentNode.insertBefore(el, refEl);
      else refEl.appendChild(el);
    } else {
      doc.body.appendChild(el);
    }
    return el;
  }

  // ---------------- styles (fallback, bo css plik może być pusty) ----------------
  function injectStyles(){
    var css = [
      '.nemo-toast{position:fixed;bottom:20px;right:20px;padding:8px 12px;border-radius:8px;background:var(--panel);color:var(--text);border:1px solid var(--border);box-shadow:var(--shadow);font-size:12px;z-index:1000;opacity:1;transition:opacity .3s;}',
      '.nemo-toast-err{color:var(--danger);border-color:var(--danger);}',
      '.nemo-toast-info{color:var(--accent);border-color:var(--accent);}',
      '.nemo-plan{border:1px solid var(--border);border-radius:10px;background:var(--panel2);margin:0 0 10px 0;max-width:900px;font-size:12px;display:none;}',
      '.nemo-plan-head{display:flex;align-items:center;gap:8px;padding:6px 10px;border-bottom:1px solid var(--border);}',
      '.nemo-plan-title{font-weight:600;} .nemo-plan-count{color:var(--muted);margin-left:auto;}',
      '.nemo-plan-body{padding:6px 10px 8px 10px;display:flex;flex-direction:column;gap:4px;}',
      '.nemo-plan-step{display:flex;align-items:center;gap:6px;padding:3px 6px;border-radius:6px;}',
      '.nemo-plan-step.pending{color:var(--muted);} .nemo-plan-step.in_progress{color:var(--accent);font-weight:600;}',
      '.nemo-plan-step.done{color:var(--ok);} .nemo-plan-step.failed{color:var(--danger);} .nemo-plan-step.skipped{color:var(--muted);}',
      '.nemo-plan-icon{font-weight:bold;min-width:16px;} .nemo-plan-text{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}',
      '.nemo-ctx-bar{border:1px solid var(--border);border-radius:8px;background:var(--panel2);padding:6px 10px;margin-bottom:8px;max-width:900px;font-size:12px;display:none;}',
      '.nemo-ctx-track{height:6px;background:rgba(0,0,0,.06);border-radius:3px;overflow:hidden;margin-bottom:4px;}',
      '.nemo-ctx-prog{height:100%;width:0%;background:var(--ok);transition:width .3s;}',
      '.nemo-ctx-prog.nemo-ctx-yellow{background:var(--warn);} .nemo-ctx-prog.nemo-ctx-red{background:var(--danger);}',
      '.nemo-ctx-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;}',
      '.nemo-ctx-hint{color:var(--muted);font-size:11px;}',
      '.nemo-approval{border:1px solid var(--border);border-left:4px solid var(--danger);border-radius:10px;background:var(--panel2);padding:8px 10px;margin:0 0 8px 0;max-width:900px;font-size:12px;display:flex;flex-direction:column;gap:6px;}',
      '.nemo-approval-kind{font-weight:600;color:var(--danger);} .nemo-approval-desc{white-space:pre-wrap;}',
      '.nemo-approval-detail{font-size:11px;color:var(--muted);white-space:pre-wrap;word-break:break-word;}',
      '.nemo-approval-actions{display:flex;gap:8px;margin-top:4px;}',
      '.nemo-approval-allow,.nemo-approval-deny{padding:4px 10px;font-size:12px;}',
      '.nemo-approval-allow{background:var(--ok);color:var(--on-ok);border-color:var(--ok);}',
      '.nemo-approval-deny{background:var(--danger);color:var(--on-danger);border-color:var(--danger);}',
      '.nemo-skill-badge{display:inline-block;margin-left:6px;font-size:10px;color:var(--accent);border:1px solid var(--accent);border-radius:4px;padding:0 5px;vertical-align:middle;}',
      '.nemo-skills-menu{position:absolute;z-index:200;border:1px solid var(--border);border-radius:8px;background:var(--panel);box-shadow:var(--shadow);min-width:220px;max-height:260px;overflow:auto;display:none;font-size:12px;}',
      '.nemo-skills-menu .nemo-skill-item{padding:6px 10px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}',
      '.nemo-skills-menu .nemo-skill-item:hover{background:var(--panel2);} .nemo-skills-menu .nemo-skill-item.selected{background:var(--accent);color:var(--accent-text);}',
      '.nemo-skill-list-item{display:flex;justify-content:space-between;align-items:center;padding:4px 8px;border-bottom:1px solid var(--border);font-size:12px;}',
      '.nemo-skill-list-item .nemo-skill-del{color:var(--danger);background:transparent;border:none;padding:2px 6px;cursor:pointer;font-size:11px;}'
    ].join('\n');
    var style = doc.createElement('style');
    style.textContent = css;
    doc.head.appendChild(style);
  }

  // ---------------- plan checklist ----------------
  function normalizePlanSteps(steps){
    var out = [];
    (steps || []).forEach(function(s, i){
      if(!s || typeof s !== 'object') return;
      var sid = String(s.id || ('step-' + (i + 1)));
      var text = String(s.text || '').trim();
      var status = String(s.status || 'pending').toLowerCase();
      if(['pending','in_progress','done','retry','failed','skipped'].indexOf(status) < 0) status = 'pending';
      out.push({id: sid, text: text, status: status});
    });
    return out;
  }
  function buildPlanPanel(){
    var chat = $('#chat');
    var html = '<div class="nemo-plan-head">'+
        '<span class="nemo-plan-title" id="nemo-plan-title">Plan: —</span>'+
        '<span class="nemo-plan-count" id="nemo-plan-count">(0/0)</span>'+
        '<button id="nemo-plan-toggle" class="small">▾</button>'+
        '<button id="nemo-plan-close" class="small">×</button>'+
      '</div>'+
      '<div id="nemo-plan-body" class="nemo-plan-body"></div>';
    var el = ensureEl('nemo-plan', html, chat, true);
    el.className = 'nemo-plan';
    state.planEl = el;
    var tgl = $('#nemo-plan-toggle'), clo = $('#nemo-plan-close');
    if(tgl) tgl.onclick = function(){
      var b = $('#nemo-plan-body');
      if(b) b.style.display = (b.style.display === 'none') ? 'block' : 'none';
    };
    if(clo) clo.onclick = function(){
      dismissPlan();
    };
  }
  function planSignature(plan){return JSON.stringify({title:plan&&plan.title||'',steps:(plan&&plan.steps||[]).map(function(s){return [String(s.id||''),String(s.text||'')];})});}
  function planStorageKey(plan){return 'nemo-plan-dismissed:'+String(sessionId||'none')+':'+planSignature(plan||state.plan||{});}
  function ensurePlanPill(){if(state.planPill&&state.planPill.isConnected)return state.planPill;var chat=$('#chat');if(!chat)return null;var pill=doc.createElement('button');pill.id='nemo-plan-pill';pill.className='nemo-plan-pill';pill.type='button';pill.onclick=function(){state.planDismissed=false;try{sessionStorage.removeItem(planStorageKey(state.plan));}catch(_e){}renderPlan();};chat.insertBefore(pill,chat.firstChild);state.planPill=pill;return pill;}
  function updatePlanPill(){if(!state.planPill||!state.plan)return;var steps=state.plan.steps||[],done=steps.filter(function(x){return x.status==='done';}).length;state.planPill.textContent='📋 Plan ('+done+'/'+steps.length+') · pokaż';}
  function dismissPlan(){if(!state.plan)return;state.planDismissed=true;try{sessionStorage.setItem(planStorageKey(state.plan),'1');}catch(_e){}renderPlan();}
  function formatPlanHeading(value){
    var title=String(value||'').trim();
    if(!title||/^plan$/i.test(title))return 'Plan';
    if(/^plan\s*:/i.test(title)){
      var rest=title.replace(/^plan\s*:\s*/i,'').trim();
      return (!rest||/^plan$/i.test(rest))?'Plan':'Plan: '+rest;
    }
    return 'Plan: '+title;
  }
  function renderPlan(){
    var el = $('#nemo-plan');
    if(!el){buildPlanPanel();el=$('#nemo-plan');}
    if(!el){return;}
    if(!state.plan){ el.style.display = 'none'; if(state.planPill)state.planPill.style.display='none'; return; }
    ensurePlanPill();
    if(state.planDismissed){el.style.display='none';state.planPill.style.display='inline-flex';updatePlanPill();return;}
    state.planPill.style.display='none';el.style.display = 'block';
    $('#nemo-plan-title').textContent = formatPlanHeading(state.plan.title);
    var steps = state.plan.steps || [];
    var done = steps.filter(function(s){ return s.status === 'done'; }).length;
    $('#nemo-plan-count').textContent = '(' + done + '/' + steps.length + ')';updatePlanPill();updatePlanPill();
    var body = $('#nemo-plan-body');
    body.innerHTML = '';
    steps.forEach(function(s){
      var icon = {done:'✔','in_progress':'⟳','retry':'↻','failed':'✖','skipped':'○','pending':'○'}[s.status] || '○';
      var div = doc.createElement('div');
      div.className = 'nemo-plan-step nemo-plan-' + s.status;
      div.innerHTML = '<span class="nemo-plan-icon">' + icon + '</span><span class="nemo-plan-text">' + esc(s.text) + '</span>';
      body.appendChild(div);
    });
  }
  function setPlan(title, steps, runId){
    var next={title:title||'Plan',steps:normalizePlanSteps(steps)};var sig=planSignature(next);var key=String(sessionId||'none')+':'+sig+(runId?':'+String(runId):'');
    if(key!==state.planKey){state.planKey=key;state.planDismissed=false;if(!runId){try{state.planDismissed=sessionStorage.getItem(planStorageKey(next))==='1';}catch(_e){}}}
    state.plan=next;renderPlan();
  }

  function showPlanDraft(payload, assistantDiv){
    if(!payload || !Array.isArray(payload.steps)) return;
    var box=doc.createElement('div'); box.className='nemo-plan-draft-actions';
    var title=doc.createElement('div');title.className='nemo-plan-draft-title';title.textContent='Plan do zatwierdzenia: '+(payload.title||'Plan');
    var list=doc.createElement('ol');list.className='nemo-plan-draft-list';
    payload.steps.forEach(function(step){var li=doc.createElement('li');li.textContent=step.text;list.appendChild(li);});
    var actions=doc.createElement('div');actions.className='nemo-plan-draft-buttons';
    var approve=doc.createElement('button');approve.className='primary';approve.textContent='▶ Wykonaj plan';
    var revise=doc.createElement('button');revise.textContent='✏ Popraw plan';
    var cancel=doc.createElement('button');cancel.className='danger';cancel.textContent='✕ Anuluj plan';
    approve.onclick=async function(){approve.disabled=true;try{var r=await fetchJSON('/api/chat/plan/approve',{method:'POST',body:JSON.stringify({session_id:sessionId})});setPlan(r.plan.title,r.plan.steps,'approved-'+Date.now());box.remove();if(typeof planFirstEnabled!=='undefined'){planFirstEnabled=false;var pf=document.getElementById('planFirstToggle');if(pf)pf.checked=false;try{await fetch('/api/session/plan-first',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({session_id:sessionId,enabled:false})});}catch{}}var planPrompt='Realizuj zatwierdzony plan dokładnie po kolei. Przed każdym krokiem aktualizuj plan_update na in_progress, po wykonaniu na done; w razie problemu retry lub failed. Nie pomijaj kroków i nie zmieniaj planu bez konieczności.\nZatwierdzony plan:\n'+r.plan.steps.map(function(s,i){return (i+1)+'. '+s.text;}).join('\n');if(typeof _sendNow==='function')await _sendNow(planPrompt);}catch(e){approve.disabled=false;toast('Nie udało się zatwierdzić planu: '+e.message,'err');}};
    revise.onclick=function(){if(typeof planFirstEnabled!=='undefined'){planFirstEnabled=true;var pf=document.getElementById('planFirstToggle');if(pf)pf.checked=true;try{fetch('/api/session/plan-first',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({session_id:sessionId,enabled:true})});}catch{}}var input=$('#input');if(input){input.placeholder='Napisz, co zmienić w planie…';input.focus();input.scrollIntoView({block:'nearest'});}toast('Opisz poprawki i wyślij — plan zostanie zaktualizowany bez wykonywania narzędzi.','info');};
    cancel.onclick=async function(){try{await fetchJSON('/api/chat/plan/cancel',{method:'POST',body:JSON.stringify({session_id:sessionId})});}catch{}box.remove();if(typeof planFirstEnabled!=='undefined'){planFirstEnabled=false;var pf=document.getElementById('planFirstToggle');if(pf)pf.checked=false;try{await fetch('/api/session/plan-first',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({session_id:sessionId,enabled:false})});}catch{}}toast('Plan anulowany.','info');};
    actions.append(approve,revise,cancel);box.append(title,list,actions);if(assistantDiv)assistantDiv.appendChild(box);
  }

  // ---------------- context bar ----------------
  function buildContextBar(){
    var composer = $('.composer-tools-row') || $('.composer');
    var html = '<button type="button" id="nemo-ctx-summary" class="nemo-ctx-summary" aria-expanded="false" title="Pokaż szczegóły kontekstu">'+
      '<span class="nemo-ctx-dot"></span><span id="nemo-ctx-compact">Kontekst —</span><span class="nemo-ctx-mini-track"><span id="nemo-ctx-prog" class="nemo-ctx-prog"></span></span><span class="nemo-ctx-chevron">⌄</span></button>'+
      '<div id="nemo-ctx-details" class="nemo-ctx-details" hidden>'+
      '<div class="nemo-ctx-row"><span id="nemo-ctx-txt">—</span><button id="nemo-ctx-compress" class="small">Skompresuj teraz</button></div>'+
      '<div id="nemo-ctx-breakdown" class="nemo-ctx-breakdown"></div><span id="nemo-ctx-hint" class="nemo-ctx-hint"></span></div>';
    var el = ensureEl('nemo-ctx-bar', html, composer, false);
    if(composer && el.parentNode!==composer) composer.appendChild(el);
    el.className = 'nemo-ctx-bar';
    state.ctxBar = el;
    state.ctxProg = $('#nemo-ctx-prog');
    state.ctxTxt = $('#nemo-ctx-txt');
    state.ctxHint = $('#nemo-ctx-hint');
    state.ctxCompact = $('#nemo-ctx-compact');
    state.ctxDetails = $('#nemo-ctx-details');
    state.ctxBreakdown = $('#nemo-ctx-breakdown');
    var summary = $('#nemo-ctx-summary');
    if(summary) summary.onclick = function(){var open=state.ctxDetails && state.ctxDetails.hidden; if(state.ctxDetails) state.ctxDetails.hidden=!open; summary.setAttribute('aria-expanded',open?'true':'false');};
    var cbtn = $('#nemo-ctx-compress');
    if(cbtn) cbtn.onclick = compressConversation;
  }
  async function refreshContext(){
    if(!sessionId) return;
    try{
      var d = await fetchJSON('/api/session/' + encodeURIComponent(sessionId) + '/context');
      if(!d.ok) return;
      var pct = Number(d.percent || 0);
      var used = Number(d.calibrated_estimate_tokens || d.estimated_tokens || 0);
      var b=d.breakdown||{};var fmtPart=function(k){var x=b[k]||{};return fmtNum(x.calibrated_tokens??x.tokens??0)+' tok / '+fmtNum(x.chars||0)+' znaków';};
      var win = Number(d.context_window || 0);
      if(state.ctxProg){
        state.ctxProg.style.width = Math.min(100, Math.max(0, pct)) + '%';
        state.ctxProg.className = 'nemo-ctx-prog' + (pct > 85 ? ' nemo-ctx-red' : pct > 70 ? ' nemo-ctx-yellow' : '');
      }
      if(state.ctxTxt){
        state.ctxTxt.textContent = fmtNum(used) + ' / ' + (win ? fmtNum(win) : '?') + ' tokenów (' + pct + '%)';
      }
      if(state.ctxCompact){state.ctxCompact.textContent=fmtNum(used)+' ('+pct+'%)';}
      if(state.ctxBreakdown){state.ctxBreakdown.textContent='System '+fmtNum((b.system_prompt||{}).calibrated_tokens||(b.system_prompt||{}).tokens||0)+' · Pamięć '+fmtNum((b.system_memory||{}).calibrated_tokens||(b.system_memory||{}).tokens||0)+' · Narzędzia '+fmtNum((b.builtin_tools||{}).calibrated_tokens||(b.builtin_tools||{}).tokens||0)+' · MCP '+fmtNum((b.mcp_tools||{}).calibrated_tokens||(b.mcp_tools||{}).tokens||0)+' · Historia '+fmtNum((b.history||{}).calibrated_tokens||(b.history||{}).tokens||0);}
      if(state.ctxHint){
        state.ctxHint.textContent = pct > 85 ? 'Wysokie zużycie — kompresja zalecana.' : (d.actual_prompt_tokens ? 'Estymata skalibrowana; ostatnie API: '+fmtNum(d.actual_prompt_tokens)+' tok.' : 'Szacunek payloadu (≈4 znaki/token).');
      }
      if(state.ctxTxt){state.ctxTxt.title='System: '+fmtPart('system_prompt')+' | Pamięć: '+fmtPart('system_memory')+' | Narzędzia: '+fmtPart('builtin_tools')+' | MCP: '+fmtPart('mcp_tools')+' | Historia wysyłana: '+fmtPart('history')+' | Historia zapisana: '+fmtPart('history_raw')+' | Kalibracja: '+(d.calibration_ratio?('×'+d.calibration_ratio):'brak')+' | Ostatnie rzeczywiste usage: '+fmtNum(d.actual_prompt_tokens||0)+' tok';}
      if(state.ctxBar) state.ctxBar.style.display = win ? 'flex' : 'none';
    }catch(e){ /* cichy błąd — kontekst nie blokuje chatu */ }
  }
  async function compressConversation(){
    if(!sessionId) return;
    try{
      var r = await fetchJSON('/api/session/' + encodeURIComponent(sessionId) + '/compress', { method: 'POST' });
      if(r.ok){
        await refreshContext();
        if(typeof openSession === 'function') await openSession(sessionId);
        toast('Skompresowano payload: ' + fmtNum(r.before_tokens) + ' → ' + fmtNum(r.after_tokens) + ' tok (−' + fmtNum(r.saved_tokens) + ').');
      } else {
        toast('Błąd kompresji: ' + (r.error || ''), 'err');
      }
    }catch(e){ toast('Błąd kompresji: ' + e, 'err'); }
  }
  function startContextTimer(){
    if(state.ctxTimer) clearInterval(state.ctxTimer);
    state.ctxTimer = setInterval(function(){
      if(sessionId && !document.hidden) refreshContext();
    }, 15000);
  }

  // ---------------- presets ----------------
  function buildPresetsBar(){
    // Pasek presetów w topbarze: TYLKO dropdown (przełączanie presetem).
    // Zapisywanie/usuwanie presetów jest w modalu Ustawienia -> zakładka "Instrukcja i presety".
    var status = $('.status');
    if(!status) return; // brak .status w DOM — pomiń bez rzucania
    var html = '<div id="nemo-presets-bar" class="nemo-presets-bar">'+
      '<select id="nemo-preset-select" title="Preset"><option value="">— Preset —</option></select>'+
      '</div>';
    status.insertAdjacentHTML('beforeend', html);
    state.presetSelect = $('#nemo-preset-select');
    if(state.presetSelect) state.presetSelect.onchange = applyPreset;
  }
  async function loadPresets(){
    try{
      var d = await fetchJSON('/api/presets');
      state.presets = (d && d.presets) || [];
      renderPresets();
    }catch(e){ state.presets = []; renderPresets(); }
  }
  function renderPresets(){
    var sel = state.presetSelect || $('#nemo-preset-select');
    if(!sel) return;
    var cur = sel.value;
    sel.innerHTML = '<option value="">— Presety —</option>';
    state.presets.forEach(function(p){
      var o = doc.createElement('option');
      o.value = p.name;
      o.textContent = esc(p.name);
      sel.appendChild(o);
    });
    if(state.presets.some(function(p){ return p.name === cur; })) sel.value = cur;
    else sel.value = '';
  }
  async function applyPreset(){
    var sel = state.presetSelect || $('#nemo-preset-select');
    var name = sel.value;
    if(!name) return;
    try{
      await fetchJSON('/api/presets/apply', {
        method: 'POST', body: JSON.stringify({ name: name })
      });
      var d = await fetchJSON('/api/settings');
      if(d.settings) settings = d.settings;
      fillFormFromSettings(settings);
      toast('Preset zastosowany: ' + esc(name));
    }catch(e){ toast('Błąd aplikacji presetu: ' + e, 'err'); }
  }
  async function savePresetAs(){
    var name = prompt('Nazwa nowego presetu:');
    if(!name || !name.trim()) return;
    name = name.trim();
    try{
      var preset = presetFromForm(name);
      await fetchJSON('/api/presets', { method: 'POST', body: JSON.stringify(preset) });
      await loadPresets();
      toast('Zapisano preset: ' + esc(name));
    }catch(e){ toast('Błąd zapisu presetu: ' + e, 'err'); }
  }
  async function deleteSelectedPreset(){
    var sel = state.presetSelect || $('#nemo-preset-select');
    var name = sel.value;
    if(!name) return;
    if(!confirm('Usunąć preset "' + esc(name) + '"?')) return;
    try{
      await fetchJSON('/api/presets/' + encodeURIComponent(name), { method: 'DELETE' });
      await loadPresets();
      toast('Usunięto preset: ' + esc(name));
    }catch(e){ toast('Błąd usuwania presetu: ' + e, 'err'); }
  }
  function presetFromForm(name){
    var llm = {};
    var el = $('#providerTemplate'); if(el) llm.provider = el.value;
    el = $('#baseUrl'); if(el) llm.base_url = el.value;
    el = $('#apiKey'); if(el) llm.api_key = el.value;
    el = $('#modelName'); if(el) llm.model = el.value;
    el = $('#temperature'); if(el) llm.temperature = parseFloat(el.value) || 0;
    el = $('#maxTokens'); if(el) llm.max_tokens = parseInt(el.value, 10) || 4096;
    el = $('#llmTimeout'); if(el) llm.timeout = parseInt(el.value, 10) || 180;
    var out = {
      name: name, provider: llm.provider, model: llm.model,
      reasoning_level: ($('#thinkingLevel') ? $('#thinkingLevel').value : 'auto'),
      temperature: llm.temperature, max_tokens: llm.max_tokens, timeout: llm.timeout,
      fallback_models: [],
      system_instruction: ($('#customPrompt') ? $('#customPrompt').value : ''),
      instruction_repeat_every: ($('#reinjectEvery') ? parseInt($('#reinjectEvery').value, 10) || 5 : 5),
      access_level: ($('#accessMode') ? $('#accessMode').value : 'workspace'),
      ask_before_risky: !!(typeof settings !== 'undefined' && settings && settings.ask_before_risky)
    };
    return out;
  }
  function fillFormFromSettings(s){
    if(!s) return;
    var llm = s.llm || {};
    var el;
    el = $('#providerTemplate'); if(el && llm.provider != null) el.value = llm.provider;
    el = $('#baseUrl'); if(el && llm.base_url != null) el.value = llm.base_url;
    el = $('#apiKey'); if(el && llm.api_key != null) el.value = llm.api_key;
    el = $('#modelName'); if(el && llm.model != null) el.value = llm.model;
    el = $('#temperature'); if(el && llm.temperature != null) el.value = llm.temperature;
    el = $('#maxTokens'); if(el && llm.max_tokens != null) el.value = llm.max_tokens;
    el = $('#llmTimeout'); if(el && llm.timeout != null) el.value = llm.timeout;
    el = $('#customPrompt'); if(el && s.custom_system_prompt != null) el.value = s.custom_system_prompt;
    el = $('#reinjectEvery'); if(el && s.reinject_every != null) el.value = s.reinject_every;
    el = $('#systemPromptEnabled'); if(el && s.system_prompt_enabled != null) el.checked = !!s.system_prompt_enabled;
    el = $('#accessMode'); if(el && s.default_access_mode) el.value = s.default_access_mode;
    el = $('#thinkingLevel'); if(el && s.default_thinking_level) el.value = s.default_thinking_level;
    el = $('#thinkingQuickLevel'); if(el && s.default_thinking_level) el.value = s.default_thinking_level;
    wireThinking();
  }

  // ---------------- reasoning capabilities ----------------
  var thinkingRequestId = 0;
  function wireThinking(){
    var requestId = ++thinkingRequestId;
    var tl = $('#thinkingLevel');
    if(!tl) return;
    var modelInp = $('#modelName');
    var provInp = $('#providerTemplate');
    function update(){
      var m = modelInp ? modelInp.value : '';
      var p = provInp ? provInp.value : '';
      var saved = tl.value || (settings && settings.default_thinking_level) || 'auto';
      fetchJSON('/api/model/capabilities?provider=' + encodeURIComponent(p) + '&model=' + encodeURIComponent(m))
        .then(function(d){
          if(requestId !== thinkingRequestId) return;
          var note = $('#thinkingNoSupport');
          var caps = (d && d.capabilities) || d || {};
          var levels = (caps.levels && caps.levels.length) ? caps.levels.slice() : ['auto','off','low','medium','high','max'];
          // Don't discard a saved value just because the provider reports conservative capabilities.
          if(levels.indexOf(saved) < 0) levels.push(saved);
          tl.innerHTML = '';
          levels.forEach(function(l){ var o=doc.createElement('option');o.value=l;o.textContent=labelForLevel(l);tl.appendChild(o); });
          tl.value=saved;tl.disabled=false;
          if(note) note.style.display=(caps.supports===false)?'block':'none';
        }).catch(function(){});
    }
    if(modelInp) modelInp.addEventListener('input', update);
    if(provInp) provInp.addEventListener('change', update);
    update();
  }

  // ---------------- approvals (Human-in-the-Loop) ----------------
  function showApproval(req){
    var aid = req.approval_id;
    var card = doc.createElement('div');
    card.className = 'nemo-approval';
    card.innerHTML =
      '<div class="nemo-approval-body">'+
      '<div class="nemo-approval-kind">' + esc(req.kind || 'akcja') + '</div>'+
      '<div class="nemo-approval-desc">' + esc(req.description || '') + '</div>'+
      '<div class="nemo-approval-detail">' + esc(req.detail || '') + '</div>'+
      '<div class="nemo-approval-actions">'+
      '<button class="nemo-approval-allow" data-id="' + esc(aid) + '">Zezwól</button>'+
      '<button class="nemo-approval-deny" data-id="' + esc(aid) + '">Odrzuć</button>'+
      '</div>'+
      '</div>';
    var chat = $('#chat');
    if(chat) chat.insertBefore(card, chat.firstChild);
    state.approvals.set(aid, card);
    card.querySelector('.nemo-approval-allow').onclick = function(){ respondApproval(aid, 'allow'); };
    card.querySelector('.nemo-approval-deny').onclick = function(){ respondApproval(aid, 'deny'); };
    // auto-deny po 5 min (backend też ma timeout, ale usuwamy kartę z UI)
    setTimeout(function(){
      if(state.approvals.has(aid)) respondApproval(aid, 'deny');
    }, 300000);
  }
  async function respondApproval(aid, decision){
    try{
      await fetchJSON('/api/approval/' + encodeURIComponent(aid), {
        method: 'POST', body: JSON.stringify({ decision: decision })
      });
    }catch(e){ /* ignoruj — backend sam odrzuci po timeoutie */ }
    var card = state.approvals.get(aid);
    if(card){ if(card.parentNode) card.parentNode.removeChild(card); state.approvals.delete(aid); }
  }

  // ---------------- SSE event bridge ----------------
  function onEvent(ev, payload){
    if(!payload) payload = {};
    if(ev === 'plan_update'){
      setPlan(payload.title, payload.steps, payload.run_id);
    } else if(ev === 'approval_request'){
      showApproval(payload);
    } else if(ev === 'skill_used'){
      toast('Skill: /' + esc(payload.name || ''), 'info');
    } else if(ev === 'status' && payload.state === 'fallback'){
      toast(payload.text || 'Przełączono na model zapasowy', 'info');
    } else if(ev === 'status' && payload.state === 'self_healing'){
      toast(payload.text || 'Self-Healing', 'info');
    } else if(ev === 'status' && payload.state === 'compressing'){
      // obsługiwane przez UI (przycisk kompresji)
    }
  }

  // ---------------- skills (/komenda) ----------------
  var SKILL_RE = /^\/([a-z0-9_-]+)(?:\s+(.*))?$/i;
  function parseSkillCommand(text){
    var t = (text || '').trim();
    if(!t.startsWith('/')) return null;
    var m = t.match(SKILL_RE);
    if(!m) return null;
    return { name: m[1].toLowerCase(), rest: m[2] || '' };
  }
  function onUserMsg(text, umsg){
    var m = parseSkillCommand(text);
    if(m && umsg){
      var badge = doc.createElement('span');
      badge.className = 'nemo-skill-badge';
      badge.textContent = 'Skill: /' + esc(m.name);
      umsg.appendChild(badge);
    }
    return m;
  }
  async function loadSkills(){
    try{
      var d = await fetchJSON('/api/skills');
      state.skills = (d && d.skills) || [];
      renderSkillsSection();
    }catch(e){ state.skills = []; renderSkillsSection(); }
  }
  function renderSkillsSection(){
    var list = $('#nemo-skills-list');
    if(!list) return;
    list.innerHTML = '';
    state.skills.forEach(function(s){
      var item = doc.createElement('div');
      item.className = 'nemo-skill-list-item';
      item.innerHTML = '<span class="nemo-skill-load" data-name="' + esc(s.name) + '" style="cursor:pointer;flex:1;">/' + esc(s.name) + '</span>'+
        '<button class="nemo-skill-del small" data-name="' + esc(s.name) + '">Usuń</button>';
      item.querySelector('.nemo-skill-del').onclick = function(){
        deleteSkill(s.name);
      };
      var load = item.querySelector('.nemo-skill-load');
      if(load) load.onclick = function(){
        var n = $('#nemo-skill-name'), c = $('#nemo-skill-content');
        if(n) n.value = s.name;
        if(c) c.value = s.content || '';
      };
      list.appendChild(item);
    });
  }
  async function deleteSkill(name){
    try{
      await fetchJSON('/api/skills/' + encodeURIComponent(name), { method: 'DELETE' });
      await loadSkills();
      toast('Usunięto skill: /' + esc(name));
    }catch(e){ toast('Błąd usuwania skilla: ' + e, 'err'); }
  }
  async function saveSkillFromForm(){
    var nameInp = $('#nemo-skill-name');
    var contentInp = $('#nemo-skill-content');
    var name = (nameInp && nameInp.value) ? nameInp.value.trim() : '';
    var content = (contentInp && contentInp.value) ? contentInp.value : '';
    if(!name) return toast('Podaj nazwę skilla', 'err');
    if(!content) return toast('Podaj treść skilla', 'err');
    try{
      await fetchJSON('/api/skills', { method: 'POST', body: JSON.stringify({ name: name, content: content }) });
      await loadSkills();
      if(nameInp) nameInp.value = '';
      if(contentInp) contentInp.value = '';
      toast('Zapisano skill: /' + esc(name));
    }catch(e){ toast('Błąd zapisu skilla: ' + e, 'err'); }
  }
  function buildSkillsSection(){
    // Reuse the existing form in Settings -> Skills. Do not inject duplicate IDs into MCP.
    var bSave = $('#nemo-skill-save'), bNew = $('#nemo-skill-new');
    if(bSave && !bSave.dataset.nemoWired){ bSave.dataset.nemoWired='1'; bSave.onclick = saveSkillFromForm; }
    if(bNew && !bNew.dataset.nemoWired){ bNew.dataset.nemoWired='1'; bNew.onclick = function(){
      var n = $('#nemo-skill-name'), c = $('#nemo-skill-content');
      if(n) n.value = ''; if(c) c.value = '';
      if(n) n.focus();
    }; }
  }
  function buildSkillsMenu(){
    var menu = doc.createElement('div');
    menu.id = 'nemo-skills-menu';
    menu.className = 'nemo-skills-menu';
    doc.body.appendChild(menu);
    state.skillsMenu = menu;
    menu.addEventListener('click', function(e){
      var item = e.target.closest ? e.target.closest('.nemo-skill-item') : null;
      if(item){
        pickSkill(item.getAttribute('data-name'));
      }
    });
  }
  function positionSkillsMenu(input){
    var menu = state.skillsMenu;
    if(!menu) return;
    var rect = input.getBoundingClientRect();
    menu.style.left = rect.left + 'px';
    menu.style.top = (rect.bottom + window.scrollY + 4) + 'px';
    menu.style.width = Math.max(rect.width, 220) + 'px';
  }
  function showSkillsMenu(input){
    var text = input.value || '';
    var m = parseSkillCommand(text);
    var menu = state.skillsMenu;
    if(!menu) return;
    if(!m || m.name.length === 0){
      menu.style.display = 'none';
      state.skillsHighlight = -1;
      return;
    }
    var filter = m.name;
    var items = state.skills.filter(function(s){ return s.name.indexOf(filter) >= 0; });
    menu.innerHTML = '';
    if(items.length === 0){
      menu.style.display = 'none';
      state.skillsHighlight = -1;
      return;
    }
    items.forEach(function(s, i){
      var div = doc.createElement('div');
      div.className = 'nemo-skill-item' + (i === state.skillsHighlight ? ' selected' : '');
      div.textContent = '/' + esc(s.name);
      div.setAttribute('data-name', s.name);
      menu.appendChild(div);
    });
    positionSkillsMenu(input);
    menu.style.display = 'block';
  }
  function hideSkillsMenu(){
    var menu = state.skillsMenu;
    if(menu) menu.style.display = 'none';
    state.skillsHighlight = -1;
  }
  function pickSkill(name){
    var input = $('#input');
    if(!input) return;
    input.value = '/' + esc(name) + ' ';
    input.focus();
    hideSkillsMenu();
  }
  function wireInputSkills(){
    var input = $('#input');
    if(!input) return;
    input.addEventListener('input', function(){
      showSkillsMenu(input);
    });
    input.addEventListener('keydown', function(e){
      var menu = state.skillsMenu;
      if(!menu || menu.style.display !== 'block') return;
      if(e.key === 'Escape'){
        hideSkillsMenu();
        return;
      }
      if(e.key === 'ArrowDown'){
        e.preventDefault();
        var items = menu.querySelectorAll('.nemo-skill-item');
        if(items.length){
          state.skillsHighlight = (state.skillsHighlight + 1) % items.length;
          items.forEach(function(it, i){ it.classList.toggle('selected', i === state.skillsHighlight); });
        }
        return;
      }
      if(e.key === 'ArrowUp'){
        e.preventDefault();
        var items = menu.querySelectorAll('.nemo-skill-item');
        if(items.length){
          state.skillsHighlight = (state.skillsHighlight - 1 + items.length) % items.length;
          items.forEach(function(it, i){ it.classList.toggle('selected', i === state.skillsHighlight); });
        }
        return;
      }
      if(e.key === 'Enter' || e.key === 'Tab'){
        e.preventDefault();
        var items = menu.querySelectorAll('.nemo-skill-item');
        if(state.skillsHighlight >= 0 && items[state.skillsHighlight]){
          pickSkill(items[state.skillsHighlight].getAttribute('data-name'));
        } else if(items[0]){
          pickSkill(items[0].getAttribute('data-name'));
        }
        return;
      }
    });
    input.addEventListener('blur', function(){
      setTimeout(hideSkillsMenu, 150);
    });
    input.addEventListener('focus', function(){
      if(input.value && input.value.startsWith('/')) showSkillsMenu(input);
    });
  }

  // ---------------- init ----------------
  function init(){
    // defensywna inicjalizacja: każdy builder w osobnym try/catch,
    // żeby jeden brakujący element DOM (wyścig z ui.html) nie rozwalił reszty
    function safe(fn){ try{ fn(); }catch(e){ try{ console.warn('NemoAddons init skip:', e); }catch(_e){} } }
    safe(injectStyles);
    safe(buildPlanPanel);
    safe(buildContextBar);
    safe(buildPresetsBar);
    safe(buildSkillsSection);
    safe(buildSkillsMenu);
    safe(wireThinking);
    safe(wireInputSkills);
    safe(startContextTimer);
    safe(loadPresets);
    safe(loadSkills);
    win.NemoAddons = {
      onEvent: onEvent,
      showPlanDraft: showPlanDraft,
      onUserMsg: onUserMsg,
      refreshContext: refreshContext,
      renderPlan: renderPlan,
      setPlan: setPlan,
      clearPlan: function(){state.plan=null;state.planKey=null;state.planDismissed=false;renderPlan();},
      loadPresets: loadPresets,
      loadSkills: loadSkills,
      refreshThinking: wireThinking,
      showApproval: showApproval
    };
  }

  if(doc.readyState === 'loading'){
    doc.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
