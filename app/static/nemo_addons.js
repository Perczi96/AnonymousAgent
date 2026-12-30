/* nemo_addons.js — feature pack UI dla Anonymous Agent (Nemo)
   Lekka nakładka na app/ui.html. Nie nadpisuje żadnej istniejącej funkcji.
   Używa globalnych zmiennych/funkcji z ui.html:
     settings, sessionId, openSession, sendMessage, appendMessage,
     setBusy, setActivity, t(), pendingMsgs, renderQueue, busy,
     accessMode, modelName, thinkingLevel
   Obsługiwane zdarzenia SSE (przez window.NemoAddons.onEvent(ev, payload)):
     plan_update, approval_request, skill_used, active_skills_updated, status(fallback/compressing)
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
    skills: [], activeSkills: [], skillWarnings: [],
    skillsMenu: null,
    skillsHighlight: -1,
    ctxBar: null, ctxProg: null, ctxTxt: null, ctxHint: null, ctxSummary: null, ctxOutsideBound: false,
    thinkingSel: null, thinkingNote: null,
    ctxTimer: null, ctxCompressBusy: false, subagents: new Map(), subagentEnabled: true, activeSubagents: 0, maxSubagentConcurrency: 2, restoredSubagentSession: null
  };

  // ---------------- helpers ----------------
  function $(sel){ return doc.querySelector(sel); }
  function nt(k,v,f){ return win.nemoT ? win.nemoT(k,v,f) : (typeof v === 'string' ? v : (f || k)); }
  function fmtLoc(){ return win.nemoFmtLocale ? win.nemoFmtLocale() : 'pl-PL'; }
  function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":"&#39;"}[c];
  }); }
  function fmtNum(n){ return Number(n||0).toLocaleString(fmtLoc()); }
  function labelForLevel(l){
    var m = {
      auto: nt('thinking_auto','Auto (domyślny dla modelu)'),
      off: nt('thinking_off','Wyłączone'),
      low: nt('thinking_low','Niskie'),
      medium: nt('thinking_medium','Średnie'),
      high: nt('thinking_high','Wysokie'),
      max: nt('thinking_max','Maksymalne')
    };
    return m[l] || l;
  }
  function fetchJSON(path, opts){
    opts = opts || {};
    opts.headers = opts.headers || {};
    if(opts.body && !opts.headers['Content-Type']) opts.headers['Content-Type'] = 'application/json';
    return fetch(path, opts).then(async function(r){
      var data = await r.json().catch(function(){ return null; });
      if(!r.ok){
        var detail = data && (data.error || data.detail || data.message);
        throw new Error('HTTP ' + r.status + (detail ? ': ' + String(detail) : ''));
      }
      return data;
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
  function ensurePlanSlot(){
    var slot=$('#nemoPlanSlot');
    var composer=doc.querySelector('.main > .composer') || $('.composer');
    if(!slot && composer && composer.parentNode){
      slot=doc.createElement('div');
      slot.id='nemoPlanSlot';
      slot.className='nemo-plan-slot';
      composer.parentNode.insertBefore(slot,composer);
    }
    return slot;
  }
  function buildPlanPanel(){
    var slot = ensurePlanSlot();
    if(!slot)return;
    var html = '<div class="nemo-plan-head">'+
        '<span class="nemo-plan-title" id="nemo-plan-title">Plan: —</span>'+
        '<span class="nemo-plan-count" id="nemo-plan-count">(0/0)</span>'+
        '<button id="nemo-plan-toggle" class="small">▾</button>'+
        '<button id="nemo-plan-close" class="small">×</button>'+
      '</div>'+
      '<div id="nemo-plan-body" class="nemo-plan-body"></div>';
    var el = ensureEl('nemo-plan', html, slot, false);
    if(el.parentNode!==slot)slot.appendChild(el);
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
  function ensurePlanPill(){if(state.planPill&&state.planPill.isConnected)return state.planPill;var slot=ensurePlanSlot();if(!slot)return null;var pill=doc.createElement('button');pill.id='nemo-plan-pill';pill.className='nemo-plan-pill';pill.type='button';pill.onclick=function(){state.planDismissed=false;try{sessionStorage.removeItem(planStorageKey(state.plan));}catch(_e){}renderPlan();};slot.insertBefore(pill,slot.firstChild);state.planPill=pill;return pill;}
  function updatePlanPill(){if(!state.planPill||!state.plan)return;var steps=state.plan.steps||[],done=steps.filter(function(x){return x.status==='done';}).length;state.planPill.textContent=nt('msg_plan_pill',{done:done,total:steps.length},'📋 Plan ('+done+'/'+steps.length+') · pokaż');}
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
    var slot=ensurePlanSlot();
    if(el && slot && el.parentNode!==slot)slot.appendChild(el);
    if(!el){return;}
    if(!state.plan){ el.style.display = 'none'; if(state.planPill)state.planPill.style.display='none'; return; }
    ensurePlanPill();
    if(state.planDismissed){el.style.display='none';state.planPill.style.display='inline-flex';updatePlanPill();return;}
    state.planPill.style.display='none';el.style.display = 'block';
    $('#nemo-plan-title').textContent = formatPlanHeading(state.plan.title);
    var steps = state.plan.steps || [];
    var done = steps.filter(function(s){ return s.status === 'done'; }).length;
    $('#nemo-plan-count').textContent = '(' + done + '/' + steps.length + ')';updatePlanPill();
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
    var title=doc.createElement('div');title.className='nemo-plan-draft-title';title.textContent=nt('msg_plan_draft_title',{title:payload.title||'Plan'},'Plan do zatwierdzenia: '+(payload.title||'Plan'));
    var list=doc.createElement('ol');list.className='nemo-plan-draft-list';
    payload.steps.forEach(function(step){var li=doc.createElement('li');li.textContent=step.text;list.appendChild(li);});
    var actions=doc.createElement('div');actions.className='nemo-plan-draft-buttons';
    var approve=doc.createElement('button');approve.className='primary';approve.textContent=nt('msg_plan_approve','▶ Wykonaj plan');
    var revise=doc.createElement('button');revise.textContent=nt('msg_plan_revise','✏ Popraw plan');
    var cancel=doc.createElement('button');cancel.className='danger';cancel.textContent=nt('msg_plan_cancel','✕ Anuluj plan');
    approve.onclick=async function(){approve.disabled=true;try{var r=await fetchJSON('/api/chat/plan/approve',{method:'POST',body:JSON.stringify({session_id:sessionId})});setPlan(r.plan.title,r.plan.steps,'approved-'+Date.now());box.remove();if(typeof planFirstEnabled!=='undefined'){planFirstEnabled=false;var pf=document.getElementById('planFirstToggle');if(pf)pf.checked=false;try{await fetch('/api/session/plan-first',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({session_id:sessionId,enabled:false})});}catch{}}var planPrompt='Realizuj zatwierdzony plan dokładnie po kolei. Przed każdym krokiem aktualizuj plan_update na in_progress, po wykonaniu na done; w razie problemu retry lub failed. Nie pomijaj kroków i nie zmieniaj planu bez konieczności.\nZatwierdzony plan:\n'+r.plan.steps.map(function(s,i){return (i+1)+'. '+s.text;}).join('\n');if(typeof _sendNow==='function')await _sendNow(planPrompt);}catch(e){approve.disabled=false;toast(nt('msg_plan_approve_err',{err:e.message},'Nie udało się zatwierdzić planu: '+e.message),'err');}};
    revise.onclick=function(){if(typeof planFirstEnabled!=='undefined'){planFirstEnabled=true;var pf=document.getElementById('planFirstToggle');if(pf)pf.checked=true;try{fetch('/api/session/plan-first',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({session_id:sessionId,enabled:true})});}catch{}}var input=$('#input');if(input){input.placeholder=nt('input_placeholder_revise_plan','Napisz, co zmienić w planie…');input.focus();input.scrollIntoView({block:'nearest'});}toast(nt('msg_plan_revise_toast','Opisz poprawki i wyślij — plan zostanie zaktualizowany bez wykonywania narzędzi.'),'info');};
    cancel.onclick=async function(){try{await fetchJSON('/api/chat/plan/cancel',{method:'POST',body:JSON.stringify({session_id:sessionId})});}catch{}box.remove();if(typeof planFirstEnabled!=='undefined'){planFirstEnabled=false;var pf=document.getElementById('planFirstToggle');if(pf)pf.checked=false;try{await fetch('/api/session/plan-first',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({session_id:sessionId,enabled:false})});}catch{}}toast(nt('msg_plan_cancelled','Plan anulowany.'),'info');};
    actions.append(approve,revise,cancel);box.append(title,list,actions);if(assistantDiv)assistantDiv.appendChild(box);
  }

  // ---------------- context bar ----------------
  function buildContextBar(){
    var composer = $('.composer-tools-row') || $('.composer');
    var html = '<button type="button" id="nemo-ctx-summary" class="nemo-ctx-summary" aria-expanded="false" title="'+esc(nt('ctx_details_title','Pokaż szczegóły kontekstu'))+'" data-i18n-title="ctx_details_title">'+
      '<span class="nemo-ctx-dot"></span><span id="nemo-ctx-compact">'+esc(nt('ctx_none','Kontekst —'))+'</span><span class="nemo-ctx-mini-track"><span id="nemo-ctx-prog" class="nemo-ctx-prog"></span></span><span class="nemo-ctx-chevron">⌄</span></button>'+
      '<div id="nemo-ctx-details" class="nemo-ctx-details" hidden>'+
      '<div class="nemo-ctx-row"><span id="nemo-ctx-txt">—</span><button id="nemo-ctx-compress" class="small" data-i18n="ctx_compress_btn">'+esc(nt('ctx_compress_btn','Kompresuj teraz'))+'</button></div>'+
      '<div id="nemo-ctx-breakdown" class="nemo-ctx-breakdown"></div><span id="nemo-ctx-hint" class="nemo-ctx-hint"></span><details id="nemo-ctx-last-summary" class="nemo-ctx-last-summary" hidden><summary data-i18n="ctx_last_summary">'+esc(nt('ctx_last_summary','Ostatnie podsumowanie kompresji'))+'</summary><div id="nemo-ctx-last-summary-text"></div><small id="nemo-ctx-last-summary-meta"></small></details></div>';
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
    state.ctxSummary = summary;
    if(summary && state.ctxDetails){
      summary.setAttribute('aria-controls','nemo-ctx-details');
      // Portal the popover out of the horizontally scrollable composer toolbar.
      if(state.ctxDetails.parentNode!==doc.body) doc.body.appendChild(state.ctxDetails);
      state.ctxDetails.style.setProperty('position','fixed','important');
      state.ctxDetails.style.setProperty('z-index','10002','important');
      state.ctxDetails.style.setProperty('right','auto','important');
      state.ctxDetails.style.setProperty('bottom','auto','important');
      state.ctxDetails.style.setProperty('transform','none','important');
      var closeContext=function(){if(!state.ctxDetails)return;state.ctxDetails.hidden=true;summary.setAttribute('aria-expanded','false');};
      var placeContext=function(){
        if(!state.ctxDetails || state.ctxDetails.hidden || !summary.isConnected)return;
        var rect=summary.getBoundingClientRect(), gap=8, vw=win.innerWidth||document.documentElement.clientWidth, vh=win.innerHeight||document.documentElement.clientHeight;
        var width=Math.min(380,Math.max(220,vw-16));
        state.ctxDetails.style.width=width+'px';state.ctxDetails.style.maxWidth='calc(100vw - 16px)';
        state.ctxDetails.style.maxHeight=Math.max(140,vh-16)+'px';
        var height=state.ctxDetails.getBoundingClientRect().height;
        var left=Math.max(8,Math.min(vw-width-8,rect.right-width));
        var top=rect.top-height-gap;
        if(top<8)top=Math.min(vh-height-8,rect.bottom+gap);
        top=Math.max(8,Math.min(vh-height-8,top));
        state.ctxDetails.style.setProperty('left',left+'px','important');
        state.ctxDetails.style.setProperty('top',top+'px','important');
      };
      summary.onclick=function(e){e.preventDefault();e.stopPropagation();var open=state.ctxDetails.hidden;if(open){win.nemoCloseEnvironment?.();win.nemoCloseQuickControls?.(false);win.nemoCloseAttachmentMenu?.();var sessions=doc.getElementById('nemoSessionDropdown');if(sessions&&!sessions.hidden){sessions.hidden=true;doc.getElementById('nemoSessionBackdrop').hidden=true;doc.getElementById('nemoSpatialShell')?.classList.remove('nemo-sessions-open');doc.getElementById('nemoSessionTrigger')?.setAttribute('aria-expanded','false');}win.NemoCommandPalette?.close();}state.ctxDetails.hidden=!open;summary.setAttribute('aria-expanded',open?'true':'false');if(open)win.requestAnimationFrame(placeContext);};
      if(!state.ctxOutsideBound){
        state.ctxOutsideBound=true;
        doc.addEventListener('pointerdown',function(e){if(!state.ctxDetails||state.ctxDetails.hidden)return;if(state.ctxDetails.contains(e.target)||state.ctxSummary?.contains(e.target))return;closeContext();},true);
        doc.addEventListener('keydown',function(e){if(e.key==='Escape'&&state.ctxDetails&&!state.ctxDetails.hidden){e.preventDefault();e.stopImmediatePropagation();closeContext();state.ctxSummary?.focus();}});
        win.addEventListener('resize',placeContext);
        win.addEventListener('scroll',placeContext,true);
      }
    }
    var cbtn = $('#nemo-ctx-compress');
    if(cbtn) cbtn.onclick = compressConversation;
    if(state.ctxBar) state.ctxBar.style.display='inline-flex';
    var pill = ensureEl('nemo-subagents-toggle', '<span data-i18n="view_subagents">'+esc(nt('view_subagents','Subagenci'))+'</span>', composer, false);
    pill.className = 'nemo-subagents-toggle'; pill.setAttribute('role','switch'); pill.setAttribute('tabindex','0');
    pill.addEventListener('click', toggleSubagents);
    pill.addEventListener('keydown', function(e){if(e.key==='Enter'||e.key===' '){e.preventDefault();toggleSubagents();}});
    loadSubagentToggle();
  }
  async function refreshContext(){
    if(!sessionId){
      if(state.ctxBar)state.ctxBar.style.display='inline-flex';
      if(state.ctxCompact)state.ctxCompact.textContent=nt('ctx_none','Kontekst —');
      if(state.ctxTxt)state.ctxTxt.textContent=nt('ctx_no_session','Brak aktywnej sesji');
      if(state.ctxBreakdown)state.ctxBreakdown.textContent=nt('ctx_breakdown_empty','System 0 · Pamięć 0 · Narzędzia 0 · MCP 0 · Historia 0');
      var emptyButton=$('#nemo-ctx-compress');if(emptyButton)emptyButton.disabled=true;
      if(state.ctxHint)state.ctxHint.textContent=nt('ctx_start_hint','Rozpocznij sesję, aby wyświetlić kontekst i uruchomić kompresję.');
      return;
    }
    try{
      var d = await fetchJSON('/api/session/' + encodeURIComponent(sessionId) + '/context');
      if(!d.ok) return;
      var pct = Number(d.percent || 0);
      var used = Number(d.calibrated_estimate_tokens || d.estimated_tokens || 0);
      var b=d.breakdown||{};var fmtPart=function(k){var x=b[k]||{};return fmtNum(x.calibrated_tokens??x.tokens??0)+' tok / '+fmtNum(x.chars||0)+' '+nt('ctx_part_chars','znaków');};
      var winSize = Number(d.context_window || 0);
      if(state.ctxProg){
        state.ctxProg.style.width = Math.min(100, Math.max(0, pct)) + '%';
        state.ctxProg.className = 'nemo-ctx-prog' + (pct > 85 ? ' nemo-ctx-red' : pct > 70 ? ' nemo-ctx-yellow' : '');
      }
      if(state.ctxTxt){
        state.ctxTxt.textContent = nt('ctx_tokens_fmt',{used:fmtNum(used),win:winSize ? fmtNum(winSize) : '?',pct:pct},fmtNum(used) + ' / ' + (winSize ? fmtNum(winSize) : '?') + ' tokenów (' + pct + '%)');
      }
      if(state.ctxCompact){state.ctxCompact.textContent=fmtNum(used)+' ('+pct+'%)';}
      if(state.ctxBreakdown){state.ctxBreakdown.textContent=nt('ctx_part_system','System')+' '+fmtNum((b.system_prompt||{}).calibrated_tokens||(b.system_prompt||{}).tokens||0)+' · '+nt('ctx_part_memory','Pamięć')+' '+fmtNum((b.system_memory||{}).calibrated_tokens||(b.system_memory||{}).tokens||0)+' · '+nt('ctx_part_tools','Narzędzia')+' '+fmtNum((b.builtin_tools||{}).calibrated_tokens||(b.builtin_tools||{}).tokens||0)+' · '+nt('ctx_part_mcp','MCP')+' '+fmtNum((b.mcp_tools||{}).calibrated_tokens||(b.mcp_tools||{}).tokens||0)+' · '+nt('ctx_part_history','Historia')+' '+fmtNum((b.history||{}).calibrated_tokens||(b.history||{}).tokens||0);}
      if(state.ctxHint){
        state.ctxHint.textContent = pct > 85 ? nt('ctx_hint_high','Wysokie zużycie — kompresja zalecana.') : (d.actual_prompt_tokens ? nt('ctx_hint_calibrated',{n:fmtNum(d.actual_prompt_tokens)},'Estymata skalibrowana; ostatnie API: '+fmtNum(d.actual_prompt_tokens)+' tok.') : nt('ctx_hint_est','Szacunek payloadu (≈4 znaki/token).'));
      }
      if(state.ctxTxt){state.ctxTxt.title=nt('ctx_part_system','System')+': '+fmtPart('system_prompt')+' | '+nt('ctx_part_memory','Pamięć')+': '+fmtPart('system_memory')+' | '+nt('ctx_part_tools','Narzędzia')+': '+fmtPart('builtin_tools')+' | '+nt('ctx_part_mcp','MCP')+': '+fmtPart('mcp_tools')+' | '+nt('ctx_part_history','Historia')+': '+fmtPart('history')+' | '+nt('ctx_part_calib','Kalibracja')+': '+(d.calibration_ratio?('×'+d.calibration_ratio):nt('ctx_part_calib_none','brak'))+' | '+nt('ctx_part_actual_usage','Ostatnie rzeczywiste usage')+': '+fmtNum(d.actual_prompt_tokens||0)+' tok';}
      if(state.restoredSubagentSession!==sessionId){state.restoredSubagentSession=sessionId;state.subagents.clear();(d.subagent_cards||[]).forEach(function(item){renderSubagentEnd(item);});}
      var last=d.last_compression_summary||{};var lastBox=$('#nemo-ctx-last-summary');
      if(lastBox){lastBox.hidden=!last.text;var lastText=$('#nemo-ctx-last-summary-text');var lastMeta=$('#nemo-ctx-last-summary-meta');if(lastText)lastText.textContent=last.text||'';if(lastMeta)lastMeta.textContent=last.text?(fmtNum(last.before_tokens||0)+' → '+fmtNum(last.after_tokens||0)+' tok. • '+nt('ctx_boundary_prefix','granica')+': '+(last.boundary_reason||nt('ctx_boundary_manual','kompresja ręczna'))+' • '+nt('ctx_part_history','Historia')+': '+fmtNum(last.history_before_tokens||0)+' → '+fmtNum(last.history_after_tokens||0)+' tok. • '+new Date((last.compressed_at||0)*1000).toLocaleString(fmtLoc())):'';}
      if(state.ctxBar) state.ctxBar.style.display = 'inline-flex';
      var activeButton=$('#nemo-ctx-compress');if(activeButton)activeButton.disabled=false;
    }catch(e){ /* cichy błąd — kontekst nie blokuje chatu */ }
  }
  async function compressConversation(){
    if(!sessionId || state.ctxCompressBusy) return;
    var button=$('#nemo-ctx-compress');
    state.ctxCompressBusy=true;
    if(button){button.disabled=true;button.setAttribute('aria-busy','true');button.textContent=nt('ctx_compressing','Kompresuję...');}
    try{
      var response=await fetch('/api/session/'+encodeURIComponent(sessionId)+'/compress',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
      var result={};try{result=await response.json();}catch(_e){}
      if(!response.ok || !result.ok) throw new Error(result.error||('HTTP '+response.status));
      await refreshContext();
      if(result.compressed){
        var before=Number(result.history_before_tokens??result.before_tokens??0);
        var after=Number(result.history_after_tokens??result.after_tokens??0);
        var fixed=Number(result.fixed_tokens||0);
        toast(nt('ctx_compress_done',{before:fmtNum(before),after:fmtNum(after),saved:fmtNum(Math.max(0,before-after)),fixed:fmtNum(fixed)},'Skompresowano historię: '+fmtNum(before)+' → '+fmtNum(after)+' tok (−'+fmtNum(Math.max(0,before-after))+' tok). Stałe (system + narzędzia): '+fmtNum(fixed)+' tok.'),'info');
      }else{
        toast(result.reason||nt('ctx_compress_noop','Historia jest już minimalna — nie ma bezpiecznego zakresu do kompresji.'),'info');
      }
    }catch(e){toast(nt('ctx_compress_err',{err:String(e.message||e)},'Błąd kompresji: '+String(e.message||e)),'err');}
    finally{
      state.ctxCompressBusy=false;
      if(button){button.disabled=false;button.removeAttribute('aria-busy');button.textContent=nt('ctx_compress_btn','Kompresuj teraz');}
      await refreshContext();
    }
  }
  function stopContextTimer(){
    if(state.ctxTimer){clearInterval(state.ctxTimer);state.ctxTimer=null;}
  }
  function startContextTimer(){
    stopContextTimer();
    if(document.hidden) return;
    state.ctxTimer = setInterval(function(){
      if(sessionId && !document.hidden) refreshContext();
    }, 15000);
  }
  doc.addEventListener('visibilitychange', function(){
    if(document.hidden){ stopContextTimer(); }
    else { if(sessionId) refreshContext(); startContextTimer(); }
  });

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
    wireThinking({preferSettings:true});
  }

  // ---------------- dynamic reasoning capabilities (single source of truth: backend) ----------------
  var thinkingRequestSeq = 0;
  var thinkingDebounceTimer = null;
  function thinkingLabel(level, quick){
    var key = 'thinking_' + (level === 'off' ? (quick ? 'short_off' : 'off') : level);
    if(quick && level === 'auto') key = 'thinking_quick_auto';
    if(quick && level === 'max') key = 'thinking_short_max';
    var fallback = {auto:quick?'Auto':'Auto (domyślny dla modelu)',off:quick?'Wył.':'Wyłączone',low:quick?'Niskie':'Niskie',medium:quick?'Średnie':'Średnie',high:quick?'Wysokie':'Wysokie',max:quick?'Maks.':'Maksymalne'};
    return nt(key, fallback[level] || level);
  }
  function renderThinkingSelectors(caps, selected, notifyCoercion, previous){
    var full = $('#thinkingLevel');
    var quick = $('#thinkingQuickLevel');
    if(!full) return;
    caps = caps || {};
    var levels = Array.isArray(caps.allowed_levels) && caps.allowed_levels.length ? caps.allowed_levels.slice() : ['off'];
    var effective = levels.indexOf(selected) >= 0 ? selected : (levels.indexOf(caps.default_level) >= 0 ? caps.default_level : levels[0]);
    [full, quick].filter(Boolean).forEach(function(sel){
      var isQuick = sel.id === 'thinkingQuickLevel';
      var frag = doc.createDocumentFragment();
      levels.forEach(function(level){ var opt=doc.createElement('option'); opt.value=level; opt.textContent=thinkingLabel(level,isQuick); frag.appendChild(opt); });
      sel.replaceChildren(frag);
      sel.value = effective;
      sel.disabled = caps.supported === false;
      var rejected = caps.capability_state === 'rejected' || caps.reason_code === 'reasoning_param_rejected';
      var unverified = caps.source === 'fallback_generic' && !rejected && caps.supported !== false;
      var hint = rejected ? nt('thinking_rejected_hint','Endpoint odrzuca regulację myślenia; Auto nie gwarantuje wyłączenia rozumowania.')
        : (unverified ? nt('thinking_unverified_hint','Profil modelu niezweryfikowany — domyślnie Auto; rzeczywiste wsparcie zależy od endpointu.')
        : (caps.supported === false ? nt('model_thinking_no_support','Ten model nie obsługuje regulacji poziomu myślenia.')
        : (caps.reason_code === 'subset' ? nt('thinking_subset_hint','Ten model udostępnia tylko część poziomów myślenia.') : '')));
      sel.title = isQuick ? hint : '';
    });
    var note = $('#thinkingNoSupport');
    if(note){
      var rejected = caps.capability_state === 'rejected' || caps.reason_code === 'reasoning_param_rejected';
      var unverified = caps.source === 'fallback_generic' && !rejected && caps.supported !== false;
      var hint = rejected ? nt('thinking_rejected_hint','Endpoint odrzuca regulację myślenia; Auto nie gwarantuje wyłączenia rozumowania.')
        : (unverified ? nt('thinking_unverified_hint','Profil modelu niezweryfikowany — domyślnie Auto; rzeczywiste wsparcie zależy od endpointu.')
        : (caps.supported === false ? nt('model_thinking_no_support','Ten model nie obsługuje regulacji poziomu myślenia.')
        : (caps.reason_code === 'subset' ? nt('thinking_subset_hint','Ten model udostępnia tylko część poziomów myślenia.') : '')));
      note.style.display = hint ? 'block' : 'none'; note.textContent = hint;
    }
    window.__nemoThinkingCapabilities = caps;
    if(notifyCoercion && previous && previous !== effective && typeof win.toast === 'function'){
      win.toast(nt('thinking_coerced',{from:thinkingLabel(previous,false),to:thinkingLabel(effective,false)},'Poziom myślenia dopasowano: '+previous+' → '+effective),'info');
    }
    return effective;
  }
  function wireThinking(options){
    options = options || {};
    var full = $('#thinkingLevel');
    if(!full) return;
    var modelInp = $('#modelName');
    var providerInp = $('#providerTemplate');
    var baseInp = $('#baseUrl');
    function update(notify){
      var seq = ++thinkingRequestSeq;
      var model = modelInp ? String(modelInp.value || '').trim() : '';
      var provider = providerInp ? String(providerInp.value || '') : '';
      var base = baseInp ? String(baseInp.value || '').trim() : '';
      var previous = (options.preferSettings && settings && settings.default_thinking_level) || full.value || (settings && settings.default_thinking_level) || 'off';
      var query = '/api/models/thinking-capabilities?model='+encodeURIComponent(model)+'&provider='+encodeURIComponent(provider)+'&base_url='+encodeURIComponent(base)+'&current_level='+encodeURIComponent(previous);
      fetchJSON(query).then(function(data){
        if(seq !== thinkingRequestSeq) return;
        var caps = data && data.thinking_capabilities ? data.thinking_capabilities : {supported:true,verified:false,capability_state:'unknown',source:'fallback_generic',allowed_levels:['auto','off','low','medium','high'],default_level:'auto',reason_code:'generic_fallback'};
        var effective = (data && data.effective_level) || previous;
        renderThinkingSelectors(caps,effective,!!notify,previous);
      }).catch(function(){
        if(seq !== thinkingRequestSeq) return;
        renderThinkingSelectors({supported:true,verified:false,capability_state:'unknown',source:'fallback_generic',allowed_levels:['auto','off','low','medium','high'],default_level:'auto',reason_code:'generic_fallback'},'auto',false,previous);
      });
    }
    function schedule(){ clearTimeout(thinkingDebounceTimer); thinkingDebounceTimer=setTimeout(function(){update(true);},200); }
    if(modelInp && modelInp.dataset.thinkingBound!=='1'){ modelInp.dataset.thinkingBound='1'; modelInp.addEventListener('input',schedule); modelInp.addEventListener('change',schedule); }
    if(providerInp && providerInp.dataset.thinkingBound!=='1'){ providerInp.dataset.thinkingBound='1'; providerInp.addEventListener('change',schedule); }
    if(baseInp && baseInp.dataset.thinkingBound!=='1'){ baseInp.dataset.thinkingBound='1'; baseInp.addEventListener('input',schedule); }
    if(!document.documentElement.dataset.thinkingLocaleBound){
      document.documentElement.dataset.thinkingLocaleBound='1';
      win.addEventListener('nemo-language-change',function(){
        var caps=window.__nemoThinkingCapabilities;
        if(caps) renderThinkingSelectors(caps,full.value,false);
      });
      doc.addEventListener('nemo-thinking-model-change',function(){update(true);});
    }
    update(!!options.notifyCoercion);
  }

  // ---------------- approvals (Human-in-the-Loop) ----------------
  function showApproval(req){
    var aid = req.approval_id;
    var card = doc.createElement('div');
    card.className = 'nemo-approval';
    card.innerHTML =
      '<div class="nemo-approval-body">'+
      '<div class="nemo-approval-kind">' + esc(req.kind || nt('msg_approval_kind_default','akcja')) + '</div>'+
      '<div class="nemo-approval-desc">' + esc(req.description || '') + '</div>'+
      '<div class="nemo-approval-detail">' + esc(req.detail || '') + '</div>'+
      '<div class="nemo-approval-actions">'+
      '<button class="nemo-approval-allow" data-id="' + esc(aid) + '">' + esc(nt('msg_approval_allow','Zezwól')) + '</button>'+
      '<button class="nemo-approval-deny" data-id="' + esc(aid) + '">' + esc(nt('msg_approval_deny','Odrzuć')) + '</button>'+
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

  // ---------------- isolated subagents ----------------
  async function loadSubagentToggle(){try{var d=await fetchJSON('/api/settings');state.subagentEnabled=d.subagents_enabled!==false;state.maxSubagentConcurrency=Number(d.subagent_max_concurrency||2);renderSubagentToggle();if(win.nemoSyncQuickControls)win.nemoSyncQuickControls();}catch(_e){}}
  function renderSubagentToggle(){var el=$('#nemo-subagents-toggle');if(!el)return;el.classList.toggle('active',state.subagentEnabled);el.setAttribute('aria-checked',state.subagentEnabled?'true':'false');el.title=state.subagentEnabled?nt('subagents_toggle_on','Delegacja subagentów włączona'):nt('subagents_toggle_off','Delegacja subagentów wyłączona');}
  async function toggleSubagents(){var el=$('#nemo-subagents-toggle');if(el)el.setAttribute('aria-busy','true');try{var next=!state.subagentEnabled;await fetchJSON('/api/settings',{method:'POST',body:JSON.stringify({subagents_enabled:next})});state.subagentEnabled=next;renderSubagentToggle();if(win.nemoSyncQuickControls)win.nemoSyncQuickControls();}catch(e){toast(nt('subagents_toggle_err',{err:e.message},'Nie udało się zmienić ustawienia subagentów: '+e.message),'err');}finally{if(el)el.removeAttribute('aria-busy');}}
  function subagentModeLabel(mode){
    if(mode==='readonly')return nt('subagent_mode_readonly','Tylko odczyt');
    if(mode==='research')return nt('subagent_mode_research','Research (Sieć)');
    if(mode==='staging_files')return nt('subagent_mode_staging','Kopia robocza plików (Diff)');
    return mode;
  }
  function subagentCard(id,title,mode,model){
    var root=$('#chat');if(!root)return null;var wrap=$('#nemo-subagents-cards');if(!wrap){wrap=doc.createElement('section');wrap.id='nemo-subagents-cards';wrap.className='nemo-subagents-cards';root.appendChild(wrap);}
    var details=doc.createElement('details');details.className='nemo-subagent-card live';details.id='nemo-subagent-'+id;details.open=true;
    var summary=doc.createElement('summary');summary.className='nemo-subagent-head';
    var dot=doc.createElement('i');dot.className='nemo-subagent-dot';var name=doc.createElement('strong');name.textContent='Subagent • '+(title||nt('subagent_default_title','Podzadanie'));
    var badge=doc.createElement('code');badge.textContent=model||nt('subagent_same_model','Ten sam model');var metric=doc.createElement('span');metric.className='nemo-subagent-metric';metric.textContent='— → — tok';var status=doc.createElement('span');status.className='nemo-subagent-status';status.textContent=nt('subagent_status_live','Na żywo');summary.append(dot,name,badge,metric,status);
    var body=doc.createElement('div');body.className='nemo-subagent-body';var modeLabel=doc.createElement('div');modeLabel.textContent=nt('subagent_mode_prefix','Tryb: ')+subagentModeLabel(mode);var trace=doc.createElement('div');trace.className='nemo-subagent-trace';var result=doc.createElement('p');result.className='nemo-subagent-result';body.append(modeLabel,trace,result);details.append(summary,body);wrap.appendChild(details);
    return {el:details,dot:dot,status:status,metric:metric,trace:trace,result:result,mode:mode};
  }
  async function renderSubagentEnd(payload){
    var card=state.subagents.get(payload.id)||subagentCard(payload.id,payload.title,payload.mode,payload.model);if(!card)return;if(!state.subagents.has(payload.id))state.subagents.set(payload.id,card);
    if(card.el.classList.contains('live'))state.activeSubagents=Math.max(0,state.activeSubagents-1);
    card.el.classList.remove('live');card.el.classList.toggle('pending',!!(payload.staging&&payload.staging.status==='pending'));
    if(state.activeSubagents===0){var status=doc.getElementById('statusText');if(status&&status.classList.contains('orchestrating')){status.textContent=(typeof busy!=='undefined'&&busy)?nt('status_working','Pracuję...'):nt('status_ready','Gotowy');status.classList.remove('orchestrating');}}
    card.status.textContent=payload.status==='pending'?nt('subagent_status_pending','Czeka na zatwierdzenie'):payload.status==='completed'?nt('subagent_status_completed','Ukończono'):payload.status==='cancelled'?nt('subagent_status_cancelled','Anulowano'):nt('subagent_status_error','Błąd');
    card.metric.textContent=fmtNum(payload.burned_tokens||0)+' → '+fmtNum(payload.returned_tokens||0)+' tok';
    card.result.textContent=payload.summary||'';card.trace.textContent=(payload.trace||[]).map(function(x){return x.tool+(x.ok?' ✓':' ⚠');}).join(' · ');
    var count=$('#nemo-preview-subagent-count');if(count)count.textContent=String(state.subagents.size);
    var list=$('#nemo-preview-subagent-list');if(list){list.replaceChildren();state.subagents.forEach(function(item){var row=doc.createElement('div');row.className='nemo-preview-subagent-item';row.textContent=item.el.querySelector('strong')?.textContent+' · '+item.status.textContent+' · '+subagentModeLabel(item.mode);row.tabIndex=0;row.onclick=function(){item.el.open=true;item.el.scrollIntoView({behavior:'smooth',block:'center'});};list.appendChild(row);});}
    var active=$('#nemo-preview-active-count');if(active)active.textContent=nt('subagents_active_count',{active:state.activeSubagents,max:state.maxSubagentConcurrency},state.activeSubagents+' / '+state.maxSubagentConcurrency+' aktywne');
    if(payload.staging&&payload.staging.status==='pending'){
      var gate=doc.createElement('div');gate.className='nemo-diff-gate';var label=doc.createElement('strong');label.textContent=nt('diff_gate_label',{n:payload.staging.files_changed,add:payload.staging.lines_added,rem:payload.staging.lines_removed},'Kopia robocza: Zmieniono '+payload.staging.files_changed+' pliki (+'+payload.staging.lines_added+' / -'+payload.staging.lines_removed+')');
      var preview=doc.createElement('button');preview.textContent=nt('diff_gate_preview','Podgląd różnic');var apply=doc.createElement('button');apply.textContent=nt('diff_gate_apply','Zastosuj zmiany');apply.className='primary';var discard=doc.createElement('button');discard.textContent=nt('diff_gate_discard','Odrzuć');var diff=doc.createElement('div');diff.className='nemo-diff-preview';diff.hidden=true;gate.append(label,preview,apply,discard,diff);card.el.appendChild(gate);
      preview.onclick=async function(){preview.disabled=true;try{var d=await fetchJSON('/api/subagents/staging/'+payload.staging.staging_id+'/diff');diff.replaceChildren();(d.files||[]).forEach(function(f){var h=doc.createElement('h4');h.textContent=f.path+'  +'+f.lines_added+' / -'+f.lines_removed;var pre=doc.createElement('pre');String(f.diff||'').split('\n').forEach(function(line){var span=doc.createElement('span');span.textContent=line+'\n';if(line.startsWith('+')&&!line.startsWith('+++'))span.className='diff-added';else if(line.startsWith('-')&&!line.startsWith('---'))span.className='diff-removed';pre.appendChild(span);});diff.append(h,pre);});diff.hidden=false;}catch(e){toast('Diff: '+e.message,'err');}finally{preview.disabled=false;}};
      async function finish(action,button){[preview,apply,discard].forEach(function(b){b.disabled=true;});try{var response=await fetch('/api/subagents/staging/'+payload.staging.staging_id+'/'+action,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});var d={};try{d=await response.json();}catch(_e){}if(!response.ok){var detail=response.status===409?nt('diff_gate_conflict',{files:(d.conflicts||[]).join(', ')},'Konflikt plików: '+(d.conflicts||[]).join(', ')):((d.error||'HTTP '+response.status));throw new Error(detail);}label.textContent=action==='apply'?nt('diff_gate_applied','Zastosowano'):nt('diff_gate_discarded','Odrzucono');gate.classList.add('closed');card.el.classList.remove('pending');card.status.textContent=action==='apply'?nt('diff_gate_applied','Zastosowano'):nt('diff_gate_discarded','Odrzucono');}catch(e){toast(action==='apply'?nt('diff_gate_err_apply',{err:e.message},'Nie udało się zastosować zmian: '+e.message):nt('diff_gate_err_discard',{err:e.message},'Nie udało się odrzucić zmian: '+e.message),'err');[preview,apply,discard].forEach(function(b){b.disabled=false;});}}
      apply.onclick=function(){finish('apply',apply);};discard.onclick=function(){finish('discard',discard);};
    }
  }

  // ---------------- SSE event bridge ----------------
  function onEvent(ev, payload){
    if(!payload) payload = {};
    if(ev === 'subagent_start'){
      var card=subagentCard(payload.id,payload.title,payload.mode,payload.model);if(card){state.subagents.set(payload.id,card);state.activeSubagents++;var status=doc.getElementById('statusText');if(status){status.textContent=nt('status_orchestrating',{n:state.activeSubagents},'Orkiestracja ('+state.activeSubagents+')');status.classList.add('orchestrating');}}
      var count=$('#nemo-preview-subagent-count');if(count)count.textContent=String(state.subagents.size);
      var list=$('#nemo-preview-subagent-list');if(list){list.replaceChildren();state.subagents.forEach(function(item){var row=doc.createElement('div');row.className='nemo-preview-subagent-item';row.textContent=item.el.querySelector('strong')?.textContent+' · '+item.status.textContent+' · '+subagentModeLabel(item.mode);row.onclick=function(){item.el.open=true;item.el.scrollIntoView({behavior:'smooth',block:'center'});};list.appendChild(row);});}
      var activeCount=$('#nemo-preview-active-count');if(activeCount)activeCount.textContent=nt('subagents_active_count',{active:state.activeSubagents,max:state.maxSubagentConcurrency},state.activeSubagents+' / '+state.maxSubagentConcurrency+' aktywne');
    } else if(ev === 'subagent_step'){
      var active=state.subagents.get(payload.id);if(active){active.trace.textContent+=(active.trace.textContent?' · ':'')+String(payload.tool_name||'step')+' ('+payload.step+'/'+payload.max_steps+')';active.metric.textContent=fmtNum(payload.burned_tokens||0)+' tok';}
    } else if(ev === 'subagent_end'){
      renderSubagentEnd(payload);
    } else if(ev === 'plan_update'){
      setPlan(payload.title, payload.steps, payload.run_id);
    } else if(ev === 'approval_request'){
      showApproval(payload);
    } else if(ev === 'active_skills_updated'){
      applySessionSkills(payload);
    } else if(ev === 'skill_used'){
      toast('Skill: /' + String(payload.name || ''), 'info');
    } else if(ev === 'status' && payload.state === 'fallback'){
      toast(payload.text || nt('fallback_switched','Przełączono na model zapasowy'), 'info');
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
    var tokens = String(text || '').trim().split(/\s+/);
    var names = [];
    while(tokens.length && /^\/[a-z0-9_-]+$/i.test(tokens[0])){
      names.push(tokens.shift().slice(1).toLowerCase());
    }
    if(names.length && umsg){
      names.forEach(function(name){
        var badge = doc.createElement('span');
        badge.className = 'nemo-skill-badge';
        badge.textContent = 'Skill: /' + name;
        umsg.appendChild(badge);
      });
    }
    if(names.length) return { names:names, rest:tokens.join(' ') };
    if(/^\/skill\s+off(?:\s|$)/i.test(String(text||'').trim())) return null;
    return parseSkillCommand(text);
  }
  function applySessionSkills(data){
    if(!data || typeof data !== 'object') return;
    state.activeSkills = Array.isArray(data.active_skills) ? data.active_skills.filter(function(x){return x&&typeof x.name==='string';}) : [];
    state.skillWarnings = Array.isArray(data.warnings) ? data.warnings.map(function(x){return String(x||'');}).filter(Boolean) : [];
    renderActiveSkills();
  }
  async function loadSessionSkills(id){
    var bar=$('#nemoActiveSkills'), warnings=$('#nemoSkillWarnings');
    if(!id){state.activeSkills=[];state.skillWarnings=[];renderActiveSkills();return;}
    try{
      var d=await fetchJSON('/api/sessions/'+encodeURIComponent(id)+'/skills',{cache:'no-store'});
      if(typeof sessionId!=='undefined' && sessionId!==id) return;
      applySessionSkills(d);
    }catch(e){
      state.activeSkills=[];state.skillWarnings=[];
      if(bar)bar.hidden=true;if(warnings)warnings.hidden=true;
    }
  }
  function renderActiveSkills(){
    var bar=$('#nemoActiveSkills'), warningBox=$('#nemoSkillWarnings');
    if(bar){
      bar.replaceChildren();
      state.activeSkills.forEach(function(skill){
        var chip=doc.createElement('span');chip.className='nemo-active-skill-chip';
        chip.title='/' + skill.name + (skill.version ? ' • v'+skill.version : '');
        var label=doc.createElement('span');label.textContent='/'+skill.name;
        var close=doc.createElement('button');close.type='button';close.className='nemo-active-skill-remove';close.textContent='×';close.setAttribute('aria-label',nt('skills_disable_one',{name:skill.name},'Wyłącz /'+skill.name));close.title=nt('skills_disable_one',{name:skill.name},'Wyłącz /'+skill.name);
        close.addEventListener('click',function(){disableSessionSkill(skill.name,close);});
        chip.append(label,close);bar.appendChild(chip);
      });
      if(state.activeSkills.length>=2){
        var all=doc.createElement('button');all.type='button';all.className='nemo-skills-disable-all';all.textContent=nt('skills_disable_all','Wyłącz wszystkie');
        all.addEventListener('click',function(){disableSessionSkill(null,all);});bar.appendChild(all);
      }
      bar.hidden=state.activeSkills.length===0;
    }
    if(warningBox){
      warningBox.replaceChildren();
      state.skillWarnings.forEach(function(message){
        var row=doc.createElement('div');row.className='nemo-skill-warning-row';
        var text=doc.createElement('span');text.textContent=message;
        var close=doc.createElement('button');close.type='button';close.className='nemo-skill-warning-close';close.textContent='×';close.setAttribute('aria-label',nt('skills_warning_hide','Ukryj ostrzeżenie'));close.addEventListener('click',function(){row.remove();if(!warningBox.children.length)warningBox.hidden=true;});
        row.append(text,close);warningBox.appendChild(row);
      });
      warningBox.hidden=state.skillWarnings.length===0;
    }
  }
  async function disableSessionSkill(name,button){
    if(typeof sessionId==='undefined'||!sessionId){toast(nt('skills_no_session','Brak aktywnej sesji.'),'err');return;}
    if(button)button.disabled=true;
    try{
      var path='/api/sessions/'+encodeURIComponent(sessionId)+'/skills'+(name?'/'+encodeURIComponent(name):'');
      var d=await fetchJSON(path,{method:'DELETE'});
      applySessionSkills(d);
    }catch(e){toast(nt('skills_disable_err',{err:e.message},'Nie udało się wyłączyć skilla: '+e.message),'err');if(button)button.disabled=false;}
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
    list.replaceChildren();
    state.skills.forEach(function(s){
      var item = doc.createElement('div');
      item.className = 'nemo-skill-list-item';
      var details = doc.createElement('div');
      details.className = 'nemo-skill-list-details';
      var load = doc.createElement('button');
      load.type = 'button';
      load.className = 'nemo-skill-load';
      load.textContent = '/' + String(s.name || '');
      load.setAttribute('data-name', String(s.name || ''));
      var description = doc.createElement('span');
      description.className = 'nemo-skill-list-description';
      description.textContent = String(s.description || '');
      details.append(load, description);
      var remove = doc.createElement('button');
      remove.type = 'button';
      remove.className = 'nemo-skill-del small';
      remove.textContent = nt('msg_delete','Usuń');
      remove.setAttribute('data-name', String(s.name || ''));
      remove.onclick = function(){ deleteSkill(s.name); };
      load.onclick = async function(){
        try{
          var full = await fetchJSON('/api/skills/' + encodeURIComponent(s.name));
          var skill = full && full.skill ? full.skill : s;
          var n = $('#nemo-skill-name'), d = $('#nemo-skill-description'), c = $('#nemo-skill-content');
          if(n) n.value = skill.name || s.name || '';
          if(d) d.value = skill.explicit_description || '';
          // The editor is the source of truth for the complete Markdown document,
          // including YAML frontmatter. body is only the parsed body without metadata.
          if(c) c.value = (typeof skill.content === 'string' ? skill.content : (typeof skill.body === 'string' ? skill.body : (s.content || '')));
        }catch(e){ toast(nt('skills_load_err',{err:e.message},'Nie udało się wczytać skilla: ' + e.message), 'err'); }
      };
      item.append(details, remove);
      list.appendChild(item);
    });
  }
  async function deleteSkill(name){
    try{
      await fetchJSON('/api/skills/' + encodeURIComponent(name), { method: 'DELETE' });
      await loadSkills();
      toast(nt('skills_deleted',{name:esc(name)},'Usunięto skill: /' + esc(name)));
    }catch(e){ toast(nt('skills_delete_err',{err:e},'Błąd usuwania skilla: ' + e), 'err'); }
  }
  async function saveSkillFromForm(){
    var nameInp = $('#nemo-skill-name');
    var contentInp = $('#nemo-skill-content');
    var descriptionInp = $('#nemo-skill-description');
    var saveBtn = $('#nemo-skill-save');
    var name = (nameInp && nameInp.value) ? nameInp.value.trim() : '';
    var content = (contentInp && contentInp.value) ? contentInp.value : '';
    var description = (descriptionInp && descriptionInp.value) ? descriptionInp.value.trim() : '';
    if(!name) return toast(nt('skills_name_required','Podaj nazwę skilla'), 'err');
    if(!content.trim()) return toast(nt('skills_content_required','Podaj treść skilla'), 'err');
    if(saveBtn) saveBtn.disabled = true;
    try{
      var result = await fetchJSON('/api/skills', { method: 'POST', body: JSON.stringify({ name: name, content: content, description: description }) });
      if(!result || result.ok === false) throw new Error((result && result.error) || nt('skills_server_unconfirmed','Serwer nie potwierdził zapisu.'));
      await loadSkills();
      // Keep the edited document in the form so the user can verify or continue editing it.
      toast(nt('skills_saved',{name:esc(name)},'Zapisano skill: /' + esc(name) + ' (pełna treść i YAML frontmatter).'));
    }catch(e){
      var reason = e && e.message ? e.message : String(e);
      toast(nt('skills_save_err_prefix','Nie zapisano skilla /') + esc(name) + ': ' + reason, 'err');
    }finally{
      if(saveBtn) saveBtn.disabled = false;
    }
  }
  function buildSkillsSection(){
    // Reuse the existing form in Settings -> Skills. Do not inject duplicate IDs into MCP.
    var bSave = $('#nemo-skill-save'), bNew = $('#nemo-skill-new');
    if(bSave && !bSave.dataset.nemoWired){ bSave.dataset.nemoWired='1'; bSave.onclick = saveSkillFromForm; }
    if(bNew && !bNew.dataset.nemoWired){ bNew.dataset.nemoWired='1'; bNew.onclick = function(){
      var n = $('#nemo-skill-name'), d = $('#nemo-skill-description'), c = $('#nemo-skill-content');
      if(n) n.value = ''; if(d) d.value = ''; if(c) c.value = '';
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
    if(!menu || !input || menu.style.display === 'none') return;
    var rect = input.getBoundingClientRect();
    var viewportWidth = Math.max(0, window.innerWidth || doc.documentElement.clientWidth || 0);
    var safeWidth = Math.max(0, viewportWidth - 16);
    var width = Math.min(safeWidth, Math.max(Math.min(rect.width, safeWidth), Math.min(220, safeWidth)));
    var left = Math.max(8, Math.min(rect.left, viewportWidth - 8 - width));
    var maxHeight = Math.min(280, Math.max(120, rect.top - 16));
    menu.style.position = 'fixed';
    menu.style.left = left + 'px';
    menu.style.right = 'auto';
    menu.style.top = 'auto';
    menu.style.bottom = Math.max(0, window.innerHeight - rect.top + 8) + 'px';
    menu.style.width = width + 'px';
    menu.style.minWidth = '0';
    menu.style.maxWidth = safeWidth + 'px';
    menu.style.maxHeight = maxHeight + 'px';
    menu.style.overflowY = 'auto';
    menu.style.overflowX = 'hidden';
    menu.style.zIndex = '1900';
  }
  function currentSkillToken(input){
    var value=input.value||'', pos=typeof input.selectionStart==='number'?input.selectionStart:value.length;
    var before=value.slice(0,pos), tokens=before.split(/\s+/), token=tokens[tokens.length-1]||'';
    if(!token.startsWith('/')) return null;
    var prefix=before.slice(0,before.length-token.length);
    var prior=prefix.trim().split(/\s+/).filter(Boolean);
    var known=state.skills.map(function(skill){return '/'+String(skill.name||'').toLowerCase();});
    if(prior.some(function(t){return !/^\/[a-z0-9_-]+$/i.test(t) || (known.indexOf(t.toLowerCase())<0 && t.toLowerCase()!=='/skill');})) return null;
    return {token:token, start:pos-token.length, end:pos, prefix:prefix, suffix:value.slice(pos), filter:token.slice(1).toLowerCase()};
  }
  function showSkillsMenu(input){
    var menu=state.skillsMenu, context=currentSkillToken(input);
    if(!menu)return;
    if(!context){menu.style.display='none';state.skillsHighlight=-1;return;}
    var items=state.skills.filter(function(s){return String(s.name||'').toLowerCase().indexOf(context.filter)>=0;});
    var priorTokens=context.prefix.trim().split(/\s+/).filter(Boolean);
    var completingOff=priorTokens.length>0 && priorTokens[priorTokens.length-1].toLowerCase()==='/skill' && 'off'.indexOf(context.filter)===0;
    if(state.activeSkills.length && ('skill off'.indexOf(context.token.toLowerCase())>=0 || context.token==='/' || completingOff )){
      items.unshift({name:'skill off',description:nt('skills_off_desc','Wyłącza aktywne skille w tej sesji.'),isOff:true});
    }
    menu.replaceChildren();
    if(!items.length){menu.style.display='none';state.skillsHighlight=-1;return;}
    items.forEach(function(skill,i){
      var div=doc.createElement('div');div.className='nemo-skill-item'+(i===state.skillsHighlight?' selected':'');
      div.setAttribute('data-name',skill.name);div.setAttribute('data-off',skill.isOff?'1':'0');
      var name=doc.createElement('strong');name.className='nemo-skill-item-name';name.textContent='/'+skill.name;
      var desc=doc.createElement('span');desc.className='nemo-skill-item-description';desc.textContent=skill.description||nt('skills_default_desc','Skill dostępny do użycia.');
      div.append(name,desc);menu.appendChild(div);
    });
    menu.style.display='block';positionSkillsMenu(input);
  }
  function hideSkillsMenu(){var menu=state.skillsMenu;if(menu)menu.style.display='none';state.skillsHighlight=-1;}
  function pickSkill(name,isOff){
    var input=$('#input');if(!input)return;
    var context=currentSkillToken(input);if(!context)return;
    var replacement=isOff?'/skill off':'/'+name, start=context.start;
    if(isOff && context.prefix.trim().split(/\s+/).slice(-1)[0]==='/skill'){
      start=context.prefix.lastIndexOf('/skill');
    }
    input.value=input.value.slice(0,start)+replacement+' '+context.suffix;
    var caret=start+replacement.length+1;input.focus();input.setSelectionRange(caret,caret);
    hideSkillsMenu();input.dispatchEvent(new Event('input',{bubbles:true}));
  }
  function wireInputSkills(){
    var input=$('#input');if(!input)return;
    input.addEventListener('input',function(){state.skillsHighlight=-1;showSkillsMenu(input);});
    input.addEventListener('keydown',function(e){
      var menu=state.skillsMenu;if(!menu||menu.style.display!=='block')return;
      var items=menu.querySelectorAll('.nemo-skill-item');
      if(e.key==='Escape'){hideSkillsMenu();return;}
      if(e.key==='ArrowDown'||e.key==='ArrowUp'){
        e.preventDefault();if(items.length){state.skillsHighlight=(state.skillsHighlight+(e.key==='ArrowDown'?1:-1)+items.length)%items.length;items.forEach(function(it,i){it.classList.toggle('selected',i===state.skillsHighlight);});}return;
      }
      if(e.key==='Enter'||e.key==='Tab'){
        e.preventDefault();var item=items[state.skillsHighlight>=0?state.skillsHighlight:0];
        if(item)pickSkill(item.getAttribute('data-name'),item.getAttribute('data-off')==='1');
      }
    });
    input.addEventListener('blur',function(){setTimeout(hideSkillsMenu,150);});
    input.addEventListener('focus',function(){if(input.value&&input.value.indexOf('/')>=0)showSkillsMenu(input);});
    if(!state.skillsMenuViewportBound){
      state.skillsMenuViewportBound = true;
      window.addEventListener('resize',function(){if(state.skillsMenu&&state.skillsMenu.style.display==='block')positionSkillsMenu(input);},{passive:true});
      window.addEventListener('scroll',function(){if(state.skillsMenu&&state.skillsMenu.style.display==='block')positionSkillsMenu(input);},{passive:true,capture:true});
    }
  }

  function wireEnvironmentPopover(){
    var btn = doc.getElementById('environmentBtn');
    var pop = doc.getElementById('environmentPopover');
    if(!btn || !pop || btn.dataset.nemoPopoverBound === '1') return;
    btn.dataset.nemoPopoverBound = '1';
    if(pop.parentElement!==doc.body)doc.body.appendChild(pop);
    function place(){if(pop.hidden)return;var r=btn.getBoundingClientRect(),vw=win.innerWidth||doc.documentElement.clientWidth,vh=win.innerHeight||doc.documentElement.clientHeight,w=Math.min(310,vw-24),h=Math.min(pop.offsetHeight||220,vh-24);pop.style.position='fixed';pop.style.width=w+'px';pop.style.maxHeight=(vh-24)+'px';pop.style.left=Math.max(12,Math.min(vw-w-12,r.right-w))+'px';pop.style.top=Math.max(12,Math.min(vh-h-12,r.bottom+8))+'px';}
    function close(){ pop.hidden = true; btn.setAttribute('aria-expanded','false'); }
    win.nemoCloseEnvironment=close;
    btn.addEventListener('click', function(e){
      e.preventDefault(); e.stopPropagation();
      if(pop.hidden){doc.getElementById('nemoSessionDropdown')&&(doc.getElementById('nemoSessionDropdown').hidden=true);doc.getElementById('nemoSessionBackdrop')&&(doc.getElementById('nemoSessionBackdrop').hidden=true);doc.getElementById('nemoSessionTrigger')?.setAttribute('aria-expanded','false');win.nemoCloseQuickControls?.(false);doc.getElementById('nemo-ctx-details')&&(doc.getElementById('nemo-ctx-details').hidden=true);doc.getElementById('nemo-ctx-summary')?.setAttribute('aria-expanded','false');win.NemoCommandPalette?.close();win.nemoCloseAttachmentMenu?.();}
      pop.hidden = !pop.hidden;
      btn.setAttribute('aria-expanded', String(!pop.hidden));
      if(!pop.hidden)place();
    });
    pop.addEventListener('click', function(e){ e.stopPropagation(); });
    doc.addEventListener('pointerdown', function(e){if(!pop.hidden&&!pop.contains(e.target)&&!btn.contains(e.target))close();},true);
    win.addEventListener('resize',place,{passive:true});win.addEventListener('scroll',place,{passive:true,capture:true});
    doc.addEventListener('keydown', function(e){
      if(e.key === 'Escape' && !pop.hidden){ e.preventDefault();e.stopImmediatePropagation();close(); btn.focus(); }
    });
  }


  // ---------------- lokalna analityka uruchomień Nemo ----------------
  var analyticsRange = '7d';
  var lastAnalyticsData = null;
  function analyticsNumber(value){
    return Number(value || 0).toLocaleString(fmtLoc());
  }
  function analyticsCompact(value){
    var n = Number(value || 0);
    if(n >= 1000000) return (n / 1000000).toLocaleString(fmtLoc(),{minimumFractionDigits:2,maximumFractionDigits:2}) + ' M';
    if(n >= 1000) return (n / 1000).toLocaleString(fmtLoc(),{minimumFractionDigits:1,maximumFractionDigits:1}) + ' k';
    return analyticsNumber(n);
  }
  function analyticsSeconds(ms){
    if(ms == null || !Number.isFinite(Number(ms))) return '—';
    return (Number(ms) / 1000).toLocaleString(fmtLoc(),{minimumFractionDigits:1,maximumFractionDigits:1}) + ' s';
  }
  function analyticsDelta(value, suffix, invert){
    var n = Number(value);
    if(value == null || !Number.isFinite(n)){
      var missing = doc.createElement('span'); missing.textContent = '—'; return missing;
    }
    var positive = n > 0, good = invert ? !positive : positive;
    var sign = positive ? '+' : (n < 0 ? '−' : '');
    var el = doc.createElement('span');
    el.className = n === 0 ? '' : (good ? 'positive' : 'negative');
    el.textContent = sign + Math.abs(n).toLocaleString(fmtLoc(),{maximumFractionDigits:1}) + suffix;
    return el;
  }
  function analyticsSetText(id, value){
    var el = doc.getElementById(id);
    if(el) el.textContent = value;
  }
  function analyticsRenderActivity(data){
    var root = $('#analyticsActivityChart');
    if(!root) return;
    root.replaceChildren();
    var buckets = Array.isArray(data.activity_buckets) ? data.activity_buckets : [];
    var peak = Number(data.peak || 0);
    root.style.setProperty('--bucket-count', String(Math.max(1,buckets.length)));
    analyticsSetText('analyticsPeak',nt('analytics_peak',{n:analyticsNumber(peak)},'Szczyt: ' + analyticsNumber(peak) + ' zadań'));
    var max = Math.max(1,peak);
    var peakIndex = buckets.findIndex(function(b){ return Number(b.value || 0) === peak && peak > 0; });
    buckets.forEach(function(bucket,index){
      var value = Number(bucket.value || 0);
      var item = doc.createElement('div');
      item.className = 'analytics-bucket' + (index === peakIndex ? ' peak' : '');
      var number = doc.createElement('span');
      number.className = 'analytics-bucket-value';
      number.textContent = analyticsNumber(value);
      var track = doc.createElement('div');
      track.className = 'analytics-bucket-track';
      var bar = doc.createElement('div');
      bar.className = 'analytics-bucket-bar';
      bar.style.height = (value ? Math.max(3, value / max * 116) : 2) + 'px';
      bar.title = analyticsNumber(value) + nt('analytics_tasks_suffix',' zadań');
      track.appendChild(bar);
      var label = doc.createElement('span');
      label.className = 'analytics-bucket-label';
      label.textContent = String(bucket.label || '');
      item.append(number,track,label);
      root.appendChild(item);
    });
  }
  function analyticsRenderTools(items){
    var root = $('#analyticsToolsChart');
    if(!root) return;
    root.replaceChildren();
    if(!Array.isArray(items) || !items.length){
      var empty = doc.createElement('div');
      empty.className = 'analytics-tools-empty';
      empty.textContent = nt('analytics_tools_empty','Brak wywołań narzędzi w tym zakresie');
      root.appendChild(empty);
      return;
    }
    var max = Math.max(1,...items.map(function(x){return Number(x.calls || 0);}));
    items.forEach(function(tool){
      var row = doc.createElement('div'); row.className = 'analytics-tool-row';
      var head = doc.createElement('div'); head.className = 'analytics-tool-head';
      var name = doc.createElement('span'); name.className = 'analytics-tool-name'; name.textContent = String(tool.name || '');
      var stats = doc.createElement('span'); stats.className = 'analytics-tool-stats';
      stats.textContent = analyticsNumber(tool.calls) + ' • ' + (tool.success_pct == null ? '—' : Number(tool.success_pct).toLocaleString(fmtLoc(),{maximumFractionDigits:1}) + '%');
      head.append(name,stats);
      var track = doc.createElement('div'); track.className = 'analytics-tool-track';
      var fill = doc.createElement('div'); fill.className = 'analytics-tool-fill';
      var rate = Number(tool.success_pct || 0);
      if(rate < 85) fill.classList.add('low'); else if(rate < 95) fill.classList.add('mid');
      fill.style.width = (Number(tool.calls || 0) / max * 100) + '%';
      track.appendChild(fill); row.append(head,track); root.appendChild(row);
    });
  }
  function analyticsStatus(status, category){
    var map = {
      ok:[nt('analytics_status_ok','Sukces'),'ok'],
      stopped:[nt('analytics_status_stopped','Przerwano'),'stopped'],
      timeout:[nt('analytics_status_timeout','Timeout'),'timeout'],
      budget_exceeded:[nt('analytics_status_budget','Limit narzędzi'),'budget'],
      error:[category || nt('analytics_status_error','Błąd'),'error']
    };
    return map[status] || [nt('analytics_status_error','Błąd'),'error'];
  }
  function analyticsRenderRuns(rows){
    var body = $('#analyticsRunsBody');
    if(!body) return;
    body.replaceChildren();
    (Array.isArray(rows) ? rows : []).forEach(function(run){
      var tr = doc.createElement('tr');
      tr.title = run.session_id ? nt('analytics_open_session','Otwórz tę sesję w czacie') : '';
      var values = [
        String(run.title || nt('analytics_run_default','Uruchomienie')),
        String(run.model || '—'),
        analyticsNumber(run.steps),
        analyticsCompact(run.total_tokens),
        analyticsSeconds(run.duration_ms)
      ];
      values.forEach(function(value,index){
        var td = doc.createElement('td');
        td.textContent = value;
        if(index === 1) td.className = 'analytics-model';
        tr.appendChild(td);
      });
      var tdStatus = doc.createElement('td');
      var status = analyticsStatus(run.status,run.error_category);
      var badge = doc.createElement('span');
      badge.className = 'analytics-status ' + status[1];
      badge.textContent = status[0];
      tdStatus.appendChild(badge); tr.appendChild(tdStatus);
      if(run.session_id){
        tr.addEventListener('click',function(){
          win.dispatchEvent(new CustomEvent('nemo-analytics-open-session',{detail:{sessionId:String(run.session_id)}}));
        });
      }else tr.style.cursor = 'default';
      body.appendChild(tr);
    });
  }
  function renderAnalyticsData(data){
    var content = $('#analyticsContent'), empty = $('#analyticsEmpty');
    if(!content || !empty || !data) return;
    var has = !!data.has_data;
    content.hidden = false;
    content.classList.toggle('analytics-no-data',!has);
    empty.hidden = has;
    var k = data.kpi || {};
    analyticsSetText('analyticsTasks',analyticsNumber(k.tasks_total));
    var taskSub = analyticsDelta(k.tasks_delta_pct,'%');
    var taskEl = $('#analyticsTasksDelta');
    if(taskEl){taskEl.replaceChildren();taskEl.appendChild(taskSub);var suffix=doc.createElement('span');suffix.textContent=nt('analytics_kpi_tasks_ok',{n:analyticsNumber(k.tasks_ok)},' • '+analyticsNumber(k.tasks_ok)+' sukcesów');taskEl.appendChild(suffix);}
    analyticsSetText('analyticsToolRate',k.tool_success_pct == null ? '—' : Number(k.tool_success_pct).toLocaleString(fmtLoc(),{maximumFractionDigits:1})+'%');
    analyticsSetText('analyticsToolCount',k.tool_calls_total ? nt('analytics_kpi_tools_count',{ok:analyticsNumber(k.tool_calls_ok),total:analyticsNumber(k.tool_calls_total)},analyticsNumber(k.tool_calls_ok)+' udane / '+analyticsNumber(k.tool_calls_total)+' wszystkie') : '—');
    analyticsSetText('analyticsDuration',analyticsSeconds(k.avg_duration_ms));
    var durationEl = $('#analyticsDurationDelta');
    if(durationEl){
      durationEl.replaceChildren();
      if(k.avg_duration_delta_ms == null) durationEl.textContent='—';
      else{
        var d = Number(k.avg_duration_delta_ms);
        var delta = analyticsDelta(d/1000,' s',true);
        durationEl.appendChild(delta);
        var suffix2=doc.createElement('span');suffix2.textContent=d<0?nt('analytics_kpi_faster',' szybciej'):(d>0?nt('analytics_kpi_slower',' wolniej'):nt('analytics_kpi_unchanged',' bez zmian'));durationEl.appendChild(suffix2);
      }
    }
    analyticsSetText('analyticsTokens',analyticsCompact(k.total_tokens));
    analyticsSetText('analyticsTokensAvg',nt('analytics_kpi_tokens_avg',{n:analyticsCompact(k.avg_tokens_per_run)},analyticsCompact(k.avg_tokens_per_run)+' / zadanie'));
    var hitRate = (data.cache_hit_rate != null ? Number(data.cache_hit_rate) : (k.cache_hit_rate != null ? Number(k.cache_hit_rate) : null));
    var promptTok = Number(k.prompt_tokens || 0);
    var cachedTok = Number(k.cached_tokens || 0);
    if((hitRate == null || !Number.isFinite(hitRate)) && promptTok > 0 && Number.isFinite(cachedTok)){
      hitRate = Math.round(Math.min(promptTok, Math.max(0, cachedTok)) * 1000 / promptTok) / 10;
    }
    var hasCacheRate = hitRate != null && Number.isFinite(hitRate);
    analyticsSetText('analyticsCacheHitRate', hasCacheRate ? hitRate.toLocaleString(fmtLoc(),{maximumFractionDigits:1}) + '%' : '—');
    analyticsSetText('analyticsCacheTokens', (promptTok > 0 || cachedTok > 0) ? (analyticsCompact(cachedTok) + ' / ' + analyticsCompact(promptTok) + ' tok') : '—');
    if(!has) return;
    analyticsRenderActivity(data);
    analyticsRenderTools(data.top_tools || []);
    analyticsRenderRuns(data.recent_runs || []);
  }
  async function loadAnalytics(){
    var content = $('#analyticsContent'), empty = $('#analyticsEmpty');
    if(!content || !empty) return;
    try{
      var data = await fetchJSON('/api/analytics?range=' + encodeURIComponent(analyticsRange));
      lastAnalyticsData = data;
      renderAnalyticsData(data);
    }catch(e){
      content.hidden = false; content.classList.add('analytics-no-data'); empty.hidden = false;
      var st=empty.querySelector('strong'),p=empty.querySelector('p');
      if(st)st.textContent = nt('analytics_err_title','Nie udało się pobrać analityki');
      if(p)p.textContent = nt('analytics_err_desc','Sprawdź połączenie z lokalnym serwerem i odśwież widok.');
    }
  }
  // ---------------- Browser Recipes (local CDP/BiDi runner; no LLM calls) ----------------
  var selectedBrowserRecipe = null;
  var browserRecipeRows = [];
  function recipeEl(id){ return doc.getElementById(id); }
  function recipeStatus(text){ var el=recipeEl('nemoRecipesStatus'); if(el)el.textContent=String(text||''); }
  function openBrowserRecipes(){
    var modal=recipeEl('nemoRecipesModal'); if(!modal)return;
    modal.classList.add('open');modal.setAttribute('aria-hidden','false');
    refreshBrowserRecipes();
  }
  function closeBrowserRecipes(){
    var modal=recipeEl('nemoRecipesModal');if(!modal)return;
    modal.classList.remove('open');modal.setAttribute('aria-hidden','true');
  }
  function renderBrowserRecipeList(){
    var list=recipeEl('nemoRecipesList');if(!list)return;list.replaceChildren();
    if(!browserRecipeRows.length){var empty=doc.createElement('p');empty.className='hint';empty.textContent=nt('recipes_empty_list','Brak zapisanych przepisów. Nemo może zapisać sprawdzoną sekwencję przez browser_recipe(action="save").');list.appendChild(empty);return;}
    browserRecipeRows.forEach(function(row){
      var btn=doc.createElement('button');btn.type='button';btn.className='nemo-recipe-item'+(selectedBrowserRecipe&&selectedBrowserRecipe.id===row.id?' active':'');
      var title=doc.createElement('strong');title.textContent='📖 '+row.name;
      var meta=doc.createElement('small');meta.textContent=row.domain_pattern+' · '+row.steps_count+nt('recipes_steps_suffix',' kroków')+' · '+(row.last_run_status||'never');
      btn.append(title,meta);btn.addEventListener('click',function(){loadBrowserRecipe(row.id);});list.appendChild(btn);
    });
  }
  async function refreshBrowserRecipes(){
    recipeStatus(nt('recipes_loading','Ładowanie przepisów…'));
    try{var data=await fetchJSON('/api/recipes',{cache:'no-store'});browserRecipeRows=data.recipes||[];renderBrowserRecipeList();recipeStatus(nt('recipes_count',{n:browserRecipeRows.length},browserRecipeRows.length+' zapisanych przepisów · lokalnie CDP / BiDi'));}
    catch(e){recipeStatus(nt('recipes_load_err',{err:e.message},'Nie udało się pobrać przepisów: '+e.message));}
  }
  async function loadBrowserRecipe(id){
    try{
      var data=await fetchJSON('/api/recipes/'+encodeURIComponent(id),{cache:'no-store'});selectedBrowserRecipe=data.recipe;
      var empty=recipeEl('nemoRecipesEmpty'),selected=recipeEl('nemoRecipesSelected');if(empty)empty.hidden=true;if(selected)selected.hidden=false;
      recipeEl('nemoRecipesName').textContent=selectedBrowserRecipe.name||selectedBrowserRecipe.id;
      recipeEl('nemoRecipesDescription').textContent=selectedBrowserRecipe.description||'';
      var meta=recipeEl('nemoRecipesMeta');meta.replaceChildren();
      [selectedBrowserRecipe.domain_pattern,selectedBrowserRecipe.engine_hint,selectedBrowserRecipe.steps.length+nt('recipes_steps_suffix',' kroków'),'pacing '+selectedBrowserRecipe.pacing.delay_min_ms+'–'+selectedBrowserRecipe.pacing.delay_max_ms+' ms'].forEach(function(value){var chip=doc.createElement('span');chip.textContent=value;meta.appendChild(chip);});
      var steps=recipeEl('nemoRecipesSteps');steps.replaceChildren();
      selectedBrowserRecipe.steps.forEach(function(step,index){var li=doc.createElement('li');var detail=step.selector||step.scope||step.next_selector||step.url||step.output_file||step.text||'';li.textContent=(index+1)+'. '+step.type+(detail?' — '+detail:'');steps.appendChild(li);});
      var params=recipeEl('nemoRecipesParams');params.replaceChildren();
      (selectedBrowserRecipe.params||[]).forEach(function(spec){var label=doc.createElement('label');label.textContent=spec.label||spec.name;var input=doc.createElement('input');input.type=spec.type==='number'?'number':'text';input.dataset.recipeParam=spec.name;input.value=spec.default==null?'':String(spec.default);input.required=!!spec.required;label.appendChild(input);params.appendChild(label);});
      recipeEl('nemoRecipesResult').hidden=true;renderBrowserRecipeList();
    }catch(e){toast(nt('recipes_open_err',{err:e.message},'Nie udało się otworzyć przepisu: '+e.message),'err');}
  }
  async function runBrowserRecipe(){
    if(!selectedBrowserRecipe)return;
    if(typeof busy!=='undefined'&&busy){toast(nt('recipes_busy_notice','Najpierw zakończ lub zatrzymaj bieżące zadanie Nemo.'),'info');return;}
    var button=recipeEl('nemoRecipesRun');button.disabled=true;recipeStatus(nt('recipes_running','Uruchamiam lokalny runner…'));
    try{
      var sid=(typeof sessionId!=='undefined'&&sessionId)?sessionId:'';
      if(!sid){var created=await fetchJSON('/api/session/new',{method:'POST',body:JSON.stringify({access_mode:(typeof accessMode!=='undefined'?accessMode:'workspace')})});sid=created.session_id;if(typeof sessionId!=='undefined')sessionId=sid;if(typeof workspaceDirName!=='undefined')workspaceDirName=created.workspace_dir_name||sid;if(typeof updateSessionPill==='function')updateSessionPill(sid,created.workspace_dir_name||sid);}
      var values={};recipeEl('nemoRecipesParams').querySelectorAll('[data-recipe-param]').forEach(function(input){values[input.dataset.recipeParam]=input.type==='number'&&input.value!==''?Number(input.value):input.value;});
      var result=await fetchJSON('/api/recipes/'+encodeURIComponent(selectedBrowserRecipe.id)+'/run',{method:'POST',body:JSON.stringify({session_id:sid,params:values})});
      var output=recipeEl('nemoRecipesResult');output.hidden=false;output.textContent=nt('recipes_done_result',{count:result.items_extracted||0,files:(result.output_files||[]).join(', ')||nt('recipes_no_output_file','bez pliku wynikowego'),engine:result.engine||nt('recipes_active_engine','aktywny'),ms:result.duration_ms||0},'✓ Zakończono · '+(result.items_extracted||0)+' elementów · '+((result.output_files||[]).join(', ')||'bez pliku wynikowego')+'\nSilnik: '+(result.engine||'aktywny')+' · '+(result.duration_ms||0)+' ms');
      recipeStatus(nt('recipes_done_status','Przepis wykonany bez wywołań LLM.'));toast(nt('recipes_done_toast','Przepis wykonany — 0 tokenów LLM'),'info');await refreshBrowserRecipes();
    }catch(e){var out=recipeEl('nemoRecipesResult');out.hidden=false;out.textContent=nt('recipes_run_err_result',{err:e.message},'Błąd uruchomienia: '+e.message);recipeStatus(nt('recipes_run_err_status','Przepis zatrzymany. Sprawdź wskazany krok i selektor.'));toast(nt('recipes_run_err_toast',{err:e.message},'Przepis nie został ukończony: '+e.message),'err');await refreshBrowserRecipes();}
    finally{button.disabled=false;}
  }
  async function deleteBrowserRecipe(){
    if(!selectedBrowserRecipe||!win.confirm(nt('recipes_delete_confirm',{name:selectedBrowserRecipe.name},'Usunąć przepis „'+selectedBrowserRecipe.name+'”?')))return;
    try{await fetchJSON('/api/recipes/'+encodeURIComponent(selectedBrowserRecipe.id),{method:'DELETE'});selectedBrowserRecipe=null;recipeEl('nemoRecipesSelected').hidden=true;recipeEl('nemoRecipesEmpty').hidden=false;recipeStatus(nt('recipes_deleted_status','Przepis usunięty.'));await refreshBrowserRecipes();}
    catch(e){toast(nt('recipes_delete_err',{err:e.message},'Nie udało się usunąć przepisu: '+e.message),'err');}
  }
  function wireBrowserRecipes(){
    recipeEl('browserRecipesBtn')?.addEventListener('click',function(){var pop=recipeEl('environmentPopover');if(pop)pop.hidden=true;recipeEl('environmentBtn')?.setAttribute('aria-expanded','false');openBrowserRecipes();});
    recipeEl('nemoRecipesClose')?.addEventListener('click',closeBrowserRecipes);
    recipeEl('nemoRecipesModal')?.addEventListener('click',function(e){if(e.target===e.currentTarget)closeBrowserRecipes();});
    recipeEl('nemoRecipesRefresh')?.addEventListener('click',refreshBrowserRecipes);
    recipeEl('nemoRecipesRun')?.addEventListener('click',runBrowserRecipe);
    recipeEl('nemoRecipesDelete')?.addEventListener('click',deleteBrowserRecipe);
    win.addEventListener('keydown',function(e){if(e.key==='Escape')closeBrowserRecipes();});
  }

  function wireAnalytics(){
    var rangeButtons = doc.querySelectorAll('[data-analytics-range]');
    rangeButtons.forEach(function(btn){
      btn.addEventListener('click',function(){
        analyticsRange = btn.getAttribute('data-analytics-range') || '7d';
        rangeButtons.forEach(function(other){
          var active = other === btn;
          other.classList.toggle('active',active);
          other.setAttribute('aria-pressed',String(active));
        });
        loadAnalytics();
      });
    });
    var refresh = $('#analyticsRefreshBtn');
    if(refresh) refresh.addEventListener('click',loadAnalytics);
    var reset = $('#analyticsResetBtn');
    if(reset) reset.addEventListener('click',async function(){
      if(!win.confirm(nt('analytics_reset_confirm','Wyczyścić lokalną historię analityki? Tej operacji nie można cofnąć.'))) return;
      try{
        await fetchJSON('/api/analytics/reset',{method:'POST'});
        await loadAnalytics();
        toast(nt('analytics_reset_done','Wyczyszczono historię analityki'),'info');
      }catch(e){toast(nt('analytics_reset_err',{err:e.message},'Nie udało się wyczyścić analityki: '+e.message),'err');}
    });
    win.addEventListener('nemo-analytics-open',loadAnalytics);
    win.NemoAnalytics = {refresh:loadAnalytics,setRange:function(value){analyticsRange=value;loadAnalytics();}};
  }

  // ---------------- init ----------------
  function init(){
    // defensywna inicjalizacja: każdy builder w osobnym try/catch,
    // żeby jeden brakujący element DOM (wyścig z ui.html) nie rozwalił reszty
    function safe(fn){ try{ fn(); }catch(e){ try{ console.warn('NemoAddons init skip:', e); }catch(_e){} } }
    safe(injectStyles);
    safe(wireEnvironmentPopover);
    safe(wireBrowserRecipes);
    safe(wireAnalytics);
    safe(buildPlanPanel);
    safe(buildContextBar);
    safe(buildSkillsSection);
    safe(buildSkillsMenu);
    safe(wireThinking);
    safe(wireInputSkills);
    safe(startContextTimer);
    safe(loadSkills);
    if(typeof sessionId!=='undefined' && sessionId) loadSessionSkills(sessionId);
    win.addEventListener('nemo-language-change',function(){
      if(state.plan) renderPlan();
      renderSubagentToggle();
      renderActiveSkills();
      renderBrowserRecipeList();
      if(lastAnalyticsData) renderAnalyticsData(lastAnalyticsData);
      if(!sessionId) refreshContext();
    });
    win.NemoAddons = {
      onEvent: onEvent,
      showPlanDraft: showPlanDraft,
      onUserMsg: onUserMsg,
      refreshContext: refreshContext,
      renderPlan: renderPlan,
      setPlan: setPlan,
      clearPlan: function(){state.plan=null;state.planKey=null;state.planDismissed=false;renderPlan();},
      loadSkills: loadSkills,
      loadSessionSkills: loadSessionSkills,
      clearSessionSkills: function(){state.activeSkills=[];state.skillWarnings=[];renderActiveSkills();},
      applySessionSkills: applySessionSkills,
      refreshThinking: wireThinking,
      showApproval: showApproval,
      openRecipes: openBrowserRecipes,
      refreshRecipes: refreshBrowserRecipes
    };
  }

  if(doc.readyState === 'loading'){
    doc.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();


/* Nemo UX polish layer — 2026-12-13. Frontend-only, no backend or storage writes. */
(function(){
 'use strict';
 function initNemoUxPolish(){
  const $=id=>document.getElementById(id);
  const main=document.querySelector('.main'),chat=$('chat'),mission=$('nemoMissionStage');
  if(!main||!chat||!mission||$('nemoTraceAccordion'))return;

  const nt=(k,v,f)=>window.nemoT?window.nemoT(k,v,f):(typeof v==='string'?v:f||k);
  // Keep the execution trace available as a compact accordion, not a permanent card.
  const trace=document.createElement('details');
  trace.id='nemoTraceAccordion';trace.className='nemo-trace-accordion';
  trace.innerHTML='<summary><span class="nemo-trace-terminal">&gt;_</span><span><span data-i18n="trace_summary">'+nt('trace_summary','Ślad')+'</span> (<b id="nemoTraceCount">0</b>)</span><i class="nemo-trace-state-dot" aria-hidden="true"></i><span class="nemo-trace-chevron" aria-hidden="true">⌄</span></summary><div class="nemo-trace-body"></div>';
  const traceBody=trace.querySelector('.nemo-trace-body');
  const oldTrace=$('liveActivityDetails');
  if(oldTrace)traceBody.appendChild(oldTrace);
  const activityText=$('agentActivity');if(activityText){activityText.hidden=true;traceBody.appendChild(activityText);}
  main.insertBefore(trace,chat);
  mission.querySelector('.nemo-telemetry-card')?.remove();

  let traceSessionKey='nemo-trace-collapsed:none';
  let traceCollapsedByUser=false;
  try{traceCollapsedByUser=sessionStorage.getItem(traceSessionKey)==='1';}catch(_e){}
  const setTraceOpen=open=>{trace.open=!!open;};
  const saveTraceCollapse=()=>{try{sessionStorage.setItem(traceSessionKey,traceCollapsedByUser?'1':'0');}catch(_e){}};
  const setTraceSession=id=>{
   traceSessionKey='nemo-trace-collapsed:'+String(id||'none');
   try{traceCollapsedByUser=sessionStorage.getItem(traceSessionKey)==='1';}catch(_e){traceCollapsedByUser=false;}
   setTraceOpen(false);
  };
  const syncToggles=()=>{
   [['planFirstToggle','.plan-first-toggle'],['exactMode','.exact-mode-toggle']].forEach(([id,selector])=>{
    const input=$(id),label=input?.closest(selector);if(label)label.classList.toggle('is-active',!!input.checked);
   });
  };
  [['planFirstToggle','.plan-first-toggle'],['exactMode','.exact-mode-toggle']].forEach(([id,selector])=>{const input=$(id);input?.addEventListener('change',syncToggles);});
  syncToggles();
  const getMessageState=()=>!!chat.querySelector('.msg,.fold,.nemo-approval,.assistant-run,.nemo-subagents-cards');
  const updateLayout=()=>{
   const hasMessages=getMessageState();
   mission.hidden=true;
   main.classList.toggle('empty-welcome',!hasMessages);
   const count=Number($('liveActivityCount')?.textContent||0);
   trace.hidden=count===0&&!window.__nemoBusy;
  };
  const setBusy=v=>{
   const wasBusy=!!window.__nemoBusy;window.__nemoBusy=!!v;
   if(v){
    trace.hidden=false;
    if(!wasBusy){traceCollapsedByUser=false;saveTraceCollapse();}
    if(!traceCollapsedByUser)setTraceOpen(true);
   }else if(!traceCollapsedByUser){setTraceOpen(false);}
   updateLayout();
   main.classList.toggle('agent-working',!!v);
  };
  window.NemoUx={setBusy,refresh:updateLayout,setSession: setTraceSession,syncToggles};
  const chatObserver=new MutationObserver(()=>{updateLayout();updateScrollButton();});
  chatObserver.observe(chat,{childList:true,subtree:true});
  updateLayout();

  // Count, error tint and timestamps update as activity arrives.
  const history=$('liveActivityHistory');
  const refreshTrace=()=>{
   const count=history?.children.length||Number($('liveActivityCount')?.textContent||0);
   const out=$('nemoTraceCount');if(out)out.textContent=String(count);
   const latest=history?.firstElementChild?.textContent||$('agentActivity')?.textContent||'';
   const warning=/(?:\b429\b|rate.?limit|błąd|error|failed|timeout|przerwan)/i.test(latest);
   trace.classList.toggle('has-warning',warning);
   trace.classList.toggle('has-activity',count>0||!!window.__nemoBusy);
   updateLayout();
  };
  if(history)new MutationObserver(refreshTrace).observe(history,{childList:true,subtree:true,characterData:true});
  const activity=$('agentActivity');if(activity)new MutationObserver(refreshTrace).observe(activity,{childList:true,subtree:true,characterData:true});
  refreshTrace();
  trace.addEventListener('toggle',()=>trace.querySelector('summary')?.setAttribute('aria-expanded',String(trace.open)));
  trace.querySelector('summary')?.addEventListener('click',()=>{window.setTimeout(()=>{traceCollapsedByUser=!trace.open;saveTraceCollapse();},0);});

  // Remove the duplicate browser status strip and duplicate Subagents/timer controls.
  $('nemoBrowserStrip')?.remove();
  $('nemo-output-heading')?.remove();
  $('activityStrip')?.remove();
  document.querySelector('.nemo-subagents-toggle')?.setAttribute('hidden','');
  document.querySelector('.nemo-dock-token-readout')?.setAttribute('hidden','');
  document.querySelector('.nemo-telemetry-readout')?.setAttribute('hidden','');
  $('activityStrip')?.setAttribute('hidden','');

  // Preview remains in the topbar; expose the actual CDP/BiDi connection state in its tooltip.
  const preview=$('browserPreviewBtn'),browserStatus=$('browserStatus'),engine=$('environmentEngineName');
  const updatePreviewStatus=()=>{
   if(!preview)return;
   const state=(browserStatus?.textContent||nt('env_browser_disconnected','Brak połączenia')).trim();
   const engineName=(engine?.textContent||'CDP').trim();
   const connected=/(?:połącz|connected|\bok\b)/i.test(state)&&!/(?:brak|błąd|disconnected|offline)/i.test(state);
   preview.classList.toggle('browser-connected',connected);
   preview.classList.toggle('browser-disconnected',!connected);
   preview.title=nt('preview_btn_title','Podgląd przeglądarki')+' • '+engineName+' '+state;
   preview.setAttribute('aria-label',preview.title);
  };
  if(browserStatus)new MutationObserver(updatePreviewStatus).observe(browserStatus,{childList:true,subtree:true,characterData:true});
  if(engine)new MutationObserver(updatePreviewStatus).observe(engine,{childList:true,subtree:true,characterData:true});
  updatePreviewStatus();

  // Keep the full selected model name available even when the select is ellipsized.
  const model=$('quickModelSelect');
  const updateModelTitle=()=>{if(model){const name=model.selectedOptions?.[0]?.textContent?.trim()||model.value||nt('quick_model_title','Zmień aktywny model');model.title=name;}};
  if(model){model.addEventListener('change',updateModelTitle);new MutationObserver(updateModelTitle).observe(model,{childList:true,subtree:true,characterData:true});updateModelTitle();}

  // Auto-grow the one-row composer without a layout jump.
  const input=$('input');
  const resizeInput=()=>{if(!input)return;input.style.setProperty('height','auto','important');const max=window.matchMedia('(max-width: 760px)').matches?120:140;input.style.setProperty('height',Math.min(max,Math.max(42,input.scrollHeight))+'px','important');};
  if(input){input.addEventListener('input',resizeInput);input.addEventListener('focus',()=>document.querySelector('.composer')?.classList.add('composer-focused'));input.addEventListener('blur',()=>document.querySelector('.composer')?.classList.remove('composer-focused'));resizeInput();}

  // One unobtrusive jump-to-latest control appears only after scrolling up.
  const jump=document.createElement('button');jump.id='nemoChatJumpBottom';jump.type='button';jump.hidden=true;jump.textContent=nt('jump_bottom','↓ Na dół');jump.setAttribute('aria-label',nt('jump_bottom_aria','Przewiń na dół rozmowy'));main.appendChild(jump);
  function positionScrollButton(){
   if(!jump||!main)return;
   const composer=main.querySelector(':scope > .composer');
   const slot=main.querySelector(':scope > .nemo-plan-slot');
   const plan=slot&&slot.querySelector('.nemo-plan');
   const planVisible=!!(slot&&slot.getClientRects().length&&plan&&getComputedStyle(plan).display!=='none');
   const anchor=planVisible?slot:composer;
   if(!anchor)return;
   const rect=anchor.getBoundingClientRect();
   const composerRect=(composer||anchor).getBoundingClientRect();
   const top=Math.max(8,rect.top-jump.offsetHeight-8);
   jump.style.top=top+'px';
   jump.style.bottom='auto';
   jump.style.right=Math.max(8,window.innerWidth-composerRect.right+12)+'px';
  }
  function updateScrollButton(){if(!chat||!jump)return;const distance=chat.scrollHeight-chat.scrollTop-chat.clientHeight;jump.hidden=distance<180;if(!jump.hidden)positionScrollButton();}
  chat.addEventListener('scroll',updateScrollButton,{passive:true});
  jump.addEventListener('click',()=>{chat.scrollTo({top:chat.scrollHeight,behavior:window.matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth'});});
  window.addEventListener('resize',updateScrollButton,{passive:true});
  if(typeof ResizeObserver!=='undefined'){
   const layoutResizeObserver=new ResizeObserver(()=>{if(!jump.hidden)positionScrollButton();});
   const composer=main.querySelector(':scope > .composer'),slot=main.querySelector(':scope > .nemo-plan-slot');
   if(composer)layoutResizeObserver.observe(composer);
   if(slot)layoutResizeObserver.observe(slot);
  }
  updateScrollButton();
  window.addEventListener('nemo-language-change',()=>{
   updatePreviewStatus();
   updateModelTitle();
   jump.textContent=nt('jump_bottom','↓ Na dół');
   jump.setAttribute('aria-label',nt('jump_bottom_aria','Przewiń na dół rozmowy'));
  });

  // Set a real working state for resumed tasks as well as fresh sends.
  const syncStatus=()=>{const v=!!window.__nemoBusy;main.classList.toggle('agent-working',v);if(v)trace.hidden=false;};
  syncStatus();
 }
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',initNemoUxPolish,{once:true});
 else initNemoUxPolish();

 function initProfileBackupUi(){
  const section=document.getElementById('nemoBackupSettings');
  if(!section||section.dataset.backupBound==='1')return;
  section.dataset.backupBound='1';
  const nt=(k,v,f)=>typeof window.nemoT==='function'?window.nemoT(k,v,f):(f||k);
  const incEl=document.getElementById('backupIncludeSessions');
  const exportBtn=document.getElementById('backupExportBtn');
  const fileEl=document.getElementById('backupFileInput');
  const previewBtn=document.getElementById('backupPreviewBtn');
  const restoreBtn=document.getElementById('backupRestoreBtn');
  const previewBox=document.getElementById('backupPreviewBox');
  const statusEl=document.getElementById('backupStatus');
  const lanNoteEl=document.getElementById('backupLanNotice');
  if(!exportBtn||!fileEl||!previewBtn||!restoreBtn||!previewBox||!statusEl)return;

  let activePreview=null;
  const setStatus=(msg)=>{statusEl.textContent=msg||'';};
  const syncLanNotice=()=>{
   if(!lanNoteEl)return;
   const nw=(window.settings&&window.settings.app_network)||null;
   lanNoteEl.hidden=!(nw&&nw.pin_editable===false);
  };
  const clearPreview=(reason)=>{
   activePreview=null;
   restoreBtn.disabled=true;
   previewBox.hidden=true;
   previewBox.replaceChildren();
   if(reason)setStatus(reason);
  };
  const renderPreview=(data)=>{
   activePreview={preview_id:data.preview_id,zip_sha256:data.zip_sha256};
   restoreBtn.disabled=false;
   previewBox.hidden=false;
   previewBox.replaceChildren();
   const addLine=(text,cls)=>{
    const div=document.createElement('div');
    div.className=cls||'backup-preview-line';
    div.textContent=text;
    previewBox.appendChild(div);
   };
   addLine(nt('backup_preview_title',null,'Zweryfikowany podgląd przywracania'),'backup-preview-title');
   addLine('✓ '+nt('backup_preview_verified',null,'Integralność SHA-256 i schemat manifestu zweryfikowane.'));
   const bc=(data.counts&&data.counts.backup)||{};
   const lc=(data.counts&&data.counts.local)||{};
   addLine(nt('backup_preview_counts',{s:bc.sessions||0,r:bc.rules||0,m:bc.memories||0,a:bc.automations||0},'Elementy w backupie: '+(bc.sessions||0)+' sesji, '+(bc.rules||0)+' zasad, '+(bc.memories||0)+' wpisów pamięci, '+(bc.automations||0)+' automatyzacji.'));
   addLine(nt('backup_preview_local',{s:lc.sessions||0,r:lc.rules||0,m:lc.memories||0,a:lc.automations||0},'Lokalnie obecnie: '+(lc.sessions||0)+' sesji, '+(lc.rules||0)+' zasad, '+(lc.memories||0)+' wpisów pamięci, '+(lc.automations||0)+' automatyzacji.'));
   const cf=data.conflicts||{};
   addLine(nt('backup_preview_conflicts',{add:(cf.add||[]).length,overwrite:(cf.overwrite||[]).length},'Pliki do dodania: '+(cf.add||[]).length+' · do nadpisania: '+(cf.overwrite||[]).length+'.'));
   addLine('🔒 '+nt('backup_preview_secrets_note',null,'Lokalne klucze API, tokeny MCP i kod LAN PIN zostaną zachowane.'));
   if(data.manifest&&data.manifest.may_contain_sensitive_user_content){
    addLine('⚠ '+nt('backup_may_contain_sensitive',null,'Uwaga: archiwum może zawierać prywatne treści użytkownika mimo automatycznej redakcji.'),'backup-preview-line backup-privacy-warn');
   }
  };

  fileEl.addEventListener('change',()=>{
   if(activePreview)clearPreview(nt('backup_preview_invalidated',null,'Zmieniono plik — wykonaj podgląd ponownie przed przywracaniem.'));
   else clearPreview('');
  });

  exportBtn.addEventListener('click',async()=>{
   exportBtn.disabled=true;
   setStatus(nt('backup_exporting',null,'Tworzenie archiwum backupu…'));
   try{
    const res=await fetch('/api/backup/export',{
     method:'POST',
     headers:{'Content-Type':'application/json'},
     body:JSON.stringify({include_sessions:!(incEl&&incEl.checked===false)}),
    });
    if(!res.ok){
     let errMsg='HTTP '+res.status;
     try{const j=await res.json();if(j&&j.error)errMsg=j.error;}catch(_){}
     throw new Error(errMsg);
    }
    const blob=await res.blob();
    const disp=res.headers.get('Content-Disposition')||'';
    const match=/filename="?([^";]+)"?/i.exec(disp);
    const filename=match?match[1]:'nemo-profile-backup.zip';
    const url=URL.createObjectURL(blob);
    const a=document.createElement('a');
    a.href=url;a.download=filename;document.body.appendChild(a);a.click();a.remove();
    setTimeout(()=>URL.revokeObjectURL(url),2000);
    setStatus(nt('backup_export_done',null,'Wyeksportowano kopię zapasową profilu.'));
   }catch(e){
    setStatus(nt('backup_export_err',{err:e.message||String(e)},'Błąd eksportu: '+(e.message||e)));
   }finally{
    exportBtn.disabled=false;
   }
  });

  previewBtn.addEventListener('click',async()=>{
   const file=fileEl.files&&fileEl.files[0];
   if(!file){setStatus(nt('backup_choose_file',null,'Najpierw wybierz plik .zip.'));return;}
   previewBtn.disabled=true;
   restoreBtn.disabled=true;
   setStatus(nt('backup_previewing',null,'Weryfikowanie archiwum ZIP…'));
   try{
    const fd=new FormData();
    fd.append('file',file);
    const res=await fetch('/api/backup/preview',{method:'POST',body:fd});
    const data=await res.json();
    if(!res.ok||!data.ok)throw new Error((data&&data.error)||('HTTP '+res.status));
    renderPreview(data);
    setStatus('');
   }catch(e){
    clearPreview('');
    setStatus(nt('backup_preview_err',{err:e.message||String(e)},'Nieprawidłowy plik backupu: '+(e.message||e)));
   }finally{
    previewBtn.disabled=false;
   }
  });

  restoreBtn.addEventListener('click',async()=>{
   if(!activePreview||!activePreview.preview_id){
    setStatus(nt('backup_preview_required',null,'Najpierw wykonaj poprawny podgląd przywracania.'));
    return;
   }
   const payload={
    preview_id:activePreview.preview_id,
    zip_sha256:activePreview.zip_sha256,
    confirm:true,
   };
   restoreBtn.disabled=true;
   previewBtn.disabled=true;
   setStatus(nt('backup_restoring',null,'Przywracanie profilu…'));
   try{
    const res=await fetch('/api/backup/restore',{
     method:'POST',
     headers:{'Content-Type':'application/json'},
     body:JSON.stringify(payload),
    });
    const data=await res.json();
    if(!res.ok||!data.ok)throw new Error((data&&data.error)||('HTTP '+res.status));
    clearPreview('');
    fileEl.value='';
    setStatus(nt('backup_restore_done',{n:data.restored_files||0,snap:data.pre_restore_backup||'—'},'Przywrócono profil ('+(data.restored_files||0)+' plików). Utworzono lokalną kopię przed zmianą: '+(data.pre_restore_backup||'—')+'.'));
    if(typeof window.loadSettings==='function'){try{await window.loadSettings();}catch(_){}}
    if(typeof window.loadSessions==='function'){try{await window.loadSessions();}catch(_){}}
   }catch(e){
    clearPreview('');
    setStatus(nt('backup_restore_err',{err:e.message||String(e)},'Błąd przywracania: '+(e.message||e)));
   }finally{
    previewBtn.disabled=false;
   }
  });

  window.addEventListener('nemo-language-change',()=>{syncLanNotice();setStatus('');});
  document.getElementById('settingsBtn')?.addEventListener('click',()=>setTimeout(syncLanNotice,180));
  syncLanNotice();
 }
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',initProfileBackupUi,{once:true});
 else initProfileBackupUi();
})();

(function(){
 'use strict';
 const PRESET_URLS={
  nvidia:'https://integrate.api.nvidia.com/v1',
  openrouter:'https://openrouter.ai/api/v1',
  openai:'https://api.openai.com/v1',
  ollama:'http://127.0.0.1:11434/v1',
  lmstudio:'http://127.0.0.1:1234/v1',
  openai_compatible:''
 };
 const LOCAL_SET=new Set(['ollama','lmstudio']);
 const nt=(k,v,f)=>window.nemoT?window.nemoT(k,v,f):(typeof v==='string'?v:f||k);

 function initOnboardingWizard(){
  const overlay=document.getElementById('nemoOnboardingModal');
  if(!overlay||overlay.dataset.nemoBound==='1')return;
  overlay.dataset.nemoBound='1';
  const dialog=overlay.querySelector('[role="dialog"]');
  const closeBtn=document.getElementById('onbCloseBtn');
  const skipBtn=document.getElementById('onbSkipBtn');
  const backBtn=document.getElementById('onbBackBtn');
  const nextBtn=document.getElementById('onbNextBtn');
  const finishBtn=document.getElementById('onbFinishBtn');
  const langPl=document.getElementById('onbLangPl');
  const langEn=document.getElementById('onbLangEn');
  const providerSel=document.getElementById('onbProvider');
  const baseUrlInput=document.getElementById('onbBaseUrl');
  const allowLanWrap=document.getElementById('onbAllowLanWrap');
  const allowLanBox=document.getElementById('onbAllowLan');
  const apiKeyInput=document.getElementById('onbApiKey');
  const modelInput=document.getElementById('onbModel');
  const testBtn=document.getElementById('onbTestBtn');
  const probeBox=document.getElementById('onbProbeResult');
  const saveErr=document.getElementById('onbSaveError');
  const envBrowser=document.getElementById('onbEnvBrowser');
  const envSandbox=document.getElementById('onbEnvSandbox');
  const envLan=document.getElementById('onbEnvLan');
  const pinLocalNote=document.getElementById('onbPinLocalNote');
  const openBackupBtn=document.getElementById('onbOpenBackupBtn');
  const restartBtn=document.getElementById('nemoOnboardingRestartBtn');

  let step=1, prevFocus=null, statusCache=null, busy=false;

  const clearSecret=()=>{if(apiKeyInput)apiKeyInput.value='';};
  const showSaveErr=(msg)=>{if(!saveErr)return;if(!msg){saveErr.hidden=true;saveErr.textContent='';}else{saveErr.hidden=false;saveErr.textContent=msg;}};
  const renderStep=(n)=>{
   step=Math.max(1,Math.min(4,n));
   overlay.querySelectorAll('[data-onb-step]').forEach(el=>{el.hidden=Number(el.dataset.onbStep)!==step;});
   overlay.querySelectorAll('[data-onb-pill]').forEach(el=>{el.classList.toggle('active',Number(el.dataset.onbPill)===step);});
   if(backBtn)backBtn.hidden=step===1;
   if(nextBtn)nextBtn.hidden=step===4;
   if(finishBtn)finishBtn.hidden=step!==4;
   showSaveErr('');
  };
  const syncProviderFields=()=>{
   const p=providerSel?.value||'nvidia';
   const isLocal=LOCAL_SET.has(p);
   if(allowLanWrap)allowLanWrap.hidden=!isLocal;
   if(!isLocal&&allowLanBox)allowLanBox.checked=false;
   if(baseUrlInput&&!baseUrlInput.dataset.userEdited){baseUrlInput.value=PRESET_URLS[p]||'';}
   if(baseUrlInput)baseUrlInput.readOnly=(!isLocal&&p!=='openai_compatible');
  };
  const syncLangButtons=()=>{
   const cur=(window.nemoGetLang?window.nemoGetLang():'pl')==='en'?'en':'pl';
   langPl?.classList.toggle('active',cur==='pl');
   langEn?.classList.toggle('active',cur==='en');
  };
  const renderEnv=(st)=>{
   statusCache=st||statusCache||{};
   if(envBrowser)envBrowser.textContent=statusCache.browser_available?(nt('onb_env_ok','Dostępna')+' ('+(statusCache.browser_engine||'cdp')+')'):nt('onb_env_unavailable','Niedostępna (sprawdź po uruchomieniu)');
   if(envSandbox){
    const sb=statusCache.sandbox_status;
    envSandbox.textContent=sb==='active'?nt('onb_sb_active','Aktywna'):(sb==='unsupported_os'?nt('onb_sb_unsupported','Nieobsługiwana na tym systemie (fallback)'):nt('onb_sb_fallback','Tryb fallback (brak bwrap)'));
   }
   if(envLan){
    envLan.textContent=(statusCache.lan_enabled?'LAN ON':'LAN OFF')+' · '+(statusCache.pin_set?'PIN OK':'PIN —');
   }
   if(pinLocalNote)pinLocalNote.hidden=statusCache.pin_editable!==false;
  };
  const getFocusable=()=>{
   if(!dialog)return[];
   return Array.from(dialog.querySelectorAll('button,input,select,textarea,a[href],[tabindex]:not([tabindex="-1"])'))
    .filter(el=>!el.disabled&&!el.hidden&&el.offsetParent!==null);
  };
  const closeModal=(restoreFocus)=>{
   clearSecret();
   overlay.classList.remove('open');
   overlay.setAttribute('aria-hidden','true');
   if(restoreFocus&&prevFocus&&typeof prevFocus.focus==='function'){try{prevFocus.focus();}catch{}}
   prevFocus=null;
  };
  async function loadStatus(){
   try{
    const r=await fetch('/api/onboarding/status',{credentials:'same-origin'});
    if(!r.ok)return null;
    const d=await r.json();
    renderEnv(d);
    if(d.active_provider&&providerSel&&PRESET_URLS[d.active_provider]!==undefined){providerSel.value=d.active_provider;syncProviderFields();}
    if(d.active_model&&modelInput&&!modelInput.value)modelInput.value=d.active_model;
    return d;
   }catch{return null;}
  }
  async function submitComplete(action){
   if(busy)return;
   busy=true;showSaveErr('');
   const curLang=(window.nemoGetLang?window.nemoGetLang():'pl')==='en'?'en':'pl';
   const payload={action,ui_language:curLang};
   if(action==='completed'){
    const p=providerSel?.value||'nvidia';
    payload.provider=p;
    payload.model=(modelInput?.value||'').trim();
    const rawBase=(baseUrlInput?.value||'').trim();
    if(LOCAL_SET.has(p)||p==='openai_compatible')payload.base_url=rawBase;
    else payload.base_url=PRESET_URLS[p]||rawBase;
    if(LOCAL_SET.has(p)&&allowLanBox?.checked)payload.allow_local_lan=true;
    const keyVal=(apiKeyInput?.value||'').trim();
    if(keyVal)payload.api_key=keyVal;
   }
   try{
    const r=await fetch('/api/onboarding/complete',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'same-origin',body:JSON.stringify(payload)});
    const d=await r.json().catch(()=>({}));
    if(!r.ok){
     const he=d.human_error;
     showSaveErr(nt('onb_save_err',{err:(he&&he.message)||d.message||d.error||('HTTP '+r.status)},'Błąd zapisu'));
     return;
    }
    closeModal(true);
   }catch(e){
    showSaveErr(nt('onb_save_err',{err:String(e.message||e)},'Błąd zapisu'));
   }finally{
    busy=false;
   }
  }
  async function runProbe(){
   if(!probeBox||!testBtn)return;
   testBtn.disabled=true;showSaveErr('');
   probeBox.hidden=false;probeBox.className='nemo-onb-result';
   probeBox.textContent=nt('onb_testing','Testowanie połączenia…');
   const p=providerSel?.value||'nvidia';
   const body={
    provider:p,
    base_url:(LOCAL_SET.has(p)||p==='openai_compatible')?(baseUrlInput?.value||'').trim():(PRESET_URLS[p]||''),
    model:(modelInput?.value||'').trim(),
    api_key:(apiKeyInput?.value||'').trim(),
    allow_local_lan:Boolean(LOCAL_SET.has(p)&&allowLanBox?.checked),
    lang:(window.nemoGetLang?window.nemoGetLang():'pl')==='en'?'en':'pl'
   };
   try{
    const r=await fetch('/api/onboarding/test-provider',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'same-origin',body:JSON.stringify(body)});
    const d=await r.json().catch(()=>({}));
    probeBox.replaceChildren();
    const he=d.human_error;
    const ms=Number(d.latency_ms||0);
    if(r.ok&&d.connection_ok){
     const confirmed=d.tool_calling_status==='confirmed';
     probeBox.className='nemo-onb-result '+(confirmed?'ok':'warn');
     const strong=document.createElement('strong');
     strong.textContent=confirmed?nt('onb_probe_confirmed',{ms},'OK · Confirmed'):nt('onb_probe_not_confirmed',{ms},'OK · Not confirmed');
     probeBox.appendChild(strong);
    }else{
     probeBox.className='nemo-onb-result err';
     const strong=document.createElement('strong');
     strong.textContent=(he&&he.title)||nt('onb_probe_error','Błąd połączenia');
     probeBox.appendChild(strong);
     if(he&&he.message){
      const pEl=document.createElement('div');pEl.textContent=he.message;probeBox.appendChild(pEl);
     }
     if(he&&he.technical_detail){
      const det=document.createElement('details');
      const sum=document.createElement('summary');sum.textContent=nt('onb_tech_details','Szczegóły techniczne (zredagowane)');
      const pre=document.createElement('pre');pre.textContent=he.technical_detail;
      det.appendChild(sum);det.appendChild(pre);probeBox.appendChild(det);
     }
    }
   }catch(e){
    probeBox.className='nemo-onb-result err';
    probeBox.textContent=nt('onb_probe_error','Błąd połączenia');
   }finally{
    testBtn.disabled=false;
   }
  }
  async function openWizard(trigger){
   prevFocus=trigger||document.activeElement;
   clearSecret();
   if(probeBox){probeBox.hidden=true;probeBox.replaceChildren();}
   if(baseUrlInput)delete baseUrlInput.dataset.userEdited;
   syncLangButtons();syncProviderFields();renderStep(1);
   overlay.classList.add('open');
   overlay.setAttribute('aria-hidden','false');
   setTimeout(()=>{const f=getFocusable();if(f[0])f[0].focus();},10);
   await loadStatus();
  }
  window.openOnboardingWizard=openWizard;

  const setLang=async(l)=>{
   if(window.nemoSetQuickLanguage)await window.nemoSetQuickLanguage(l);
   syncLangButtons();
  };
  langPl?.addEventListener('click',()=>setLang('pl'));
  langEn?.addEventListener('click',()=>setLang('en'));
  providerSel?.addEventListener('change',()=>{if(baseUrlInput)delete baseUrlInput.dataset.userEdited;syncProviderFields();if(probeBox){probeBox.hidden=true;}});
  baseUrlInput?.addEventListener('input',()=>{baseUrlInput.dataset.userEdited='1';});
  testBtn?.addEventListener('click',runProbe);
  backBtn?.addEventListener('click',()=>renderStep(step-1));
  nextBtn?.addEventListener('click',()=>renderStep(step+1));
  finishBtn?.addEventListener('click',()=>submitComplete('completed'));
  skipBtn?.addEventListener('click',()=>submitComplete('skipped'));
  closeBtn?.addEventListener('click',()=>submitComplete('skipped'));
  openBackupBtn?.addEventListener('click',()=>{
   closeModal(false);
   window.openSettings?.('app');
   setTimeout(()=>document.getElementById('nemoBackupSettings')?.scrollIntoView({behavior:'smooth',block:'start'}),160);
  });
  restartBtn?.addEventListener('click',()=>{
   document.getElementById('settingsModalClose')?.click();
   openWizard(restartBtn);
  });
  overlay.addEventListener('keydown',(e)=>{
   if(!overlay.classList.contains('open'))return;
   if(e.key==='Escape'){e.preventDefault();submitComplete('skipped');return;}
   if(e.key==='Tab'){
    const f=getFocusable();if(!f.length)return;
    const first=f[0],last=f[f.length-1];
    if(e.shiftKey&&document.activeElement===first){e.preventDefault();last.focus();}
    else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus();}
   }
  });
  window.addEventListener('nemo-language-change',syncLangButtons);

  loadStatus().then((st)=>{if(st&&st.needs_onboarding===true)openWizard(document.activeElement);});
 }
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',initOnboardingWizard,{once:true});
 else initOnboardingWizard();
})();
