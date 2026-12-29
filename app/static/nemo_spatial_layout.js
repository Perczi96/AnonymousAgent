/* Nemo spatial shell — reference-aligned layout. Existing IDs and handlers are preserved. */
(function(){
 'use strict';
 const el=id=>document.getElementById(id), move=(n,p)=>{if(n&&p)p.appendChild(n);};
 const nt=(k,v,f)=>window.nemoT?window.nemoT(k,v,f):(typeof v==='string'?v:f||k);
 const iconPaths={
  expand_more:'M5 8l7 7 7-7',
  hub:'M12 12L5 5M12 12l7-7M12 12v8M5 5h0M19 5h0M12 20h0',
  account_tree:'M6 4v5m0 0h6m-6 0v6m6-6v6m0-6h6m-6 6h-6m6 0h6',
  terminal:'M4 6l6 6-6 6M13 18h7',
  monitoring:'M3 3v18h18M7 14l4-4 3 3 6-7',
  dataset:'M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM13 13h7v7h-7z',
  language:'M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20zM2 12h20M12 2a15 15 0 0 1 0 20M12 2a15 15 0 0 0 0 20',
  lock:'M5 10h14v11H5zM8 10V7a4 4 0 1 1 8 0v3',
  open_in_full:'M8 3H3v5M3 3l7 7M16 21h5v-5m0 5-7-7M21 8V3h-5m5 0-7 7M3 16v5h5m-5 0 7-7',
  memory:'M5 5h14v14H5zM8 2v3m4-3v3m4-3v3m4 1h3m-3 4h3m-3 4h3m-3 4h3M8 19v3m4-3v3m4-3v3m-11-3H2m3-4H2m3-4H2m3-4H2',
  psychology:'M12 3a7 7 0 0 0-7 7v3a7 7 0 0 0 14 0v-3a7 7 0 0 0-7-7zM9 10h.01M15 10h.01M9 15c2 2 4 2 6 0',
  shield_lock:'M12 22s8-4 8-11V5l-8-3-8 3v6c0 7 8 11 8 11zM9 11V9a3 3 0 0 1 6 0v2m-7 0h8v6H8z',
  schema:'M4 4h6v6H4zM14 14h6v6h-6zM14 4h6v6h-6zM10 7h4m-2 0v10h2',
  tune:'M4 6h16M4 12h16M4 18h16M8 4v4m8 2v4m-5 2v4',
  schedule:'M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20zM12 6v6l4 2'
 };
 function hydrateIcons(root=document){root.querySelectorAll('.material-symbols-outlined').forEach(n=>{const name=n.textContent.trim(),d=iconPaths[name];if(!d||n.querySelector('svg'))return;n.dataset.icon=name;n.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="'+d+'"/></svg>';});}

 function init(){
  const main=document.querySelector('.main'),top=document.querySelector('.topbar'),sidebar=document.querySelector('.sidebar');
  if(!main||!top||!sidebar||el('nemoSpatialShell'))return;
  const r={brand:sidebar.querySelector('.brand'),sidebarToggleTop:el('sidebarToggleTop'),mobileOptions:el('mobileOptionsBtn'),newSession:el('newSessionBtn'),views:el('viewSwitch'),search:el('historySearch')?.closest('.search-row'),sessions:el('sessionsList'),settings:el('settingsBtn'),shutdown:el('shutdownBtn'),access:el('accessMode')?.closest('.topbar-select-label'),model:el('quickModelSelect')?.closest('.topbar-model-group'),status:el('statusText'),session:el('sessionInfo'),environment:document.querySelector('.environment-wrap'),timer:el('taskTimer'),takeover:el('takeoverInlineBtn'),preview:el('browserPreviewBtn'),activity:el('liveActivityDetails')};
  const shell=document.createElement('header');shell.id='nemoSpatialShell';shell.className='nemo-spatial-shell';
  shell.innerHTML=[
   '<div class="nemo-top-pill nemo-brand-pill"><div class="nemo-brand-mark"><img src="/static/nemo-mask-logo.jpg" alt="Anonymous mask"></div><div class="nemo-brand-copy"><strong>ANONYMOUS</strong><span data-i18n="brand_subtitle">AGENT · NEMO</span></div><span class="nemo-pill-separator"></span><button id="nemoSessionTrigger" class="nemo-session-trigger" type="button" aria-expanded="false" aria-controls="nemoSessionDropdown"><i class="nemo-live-dot"></i><span id="nemoSessionLabel" data-i18n="session_drawer_btn">☰ Sesje</span><span class="material-symbols-outlined">expand_more</span></button><div id="nemoSessionBackdrop" class="nemo-session-backdrop" hidden></div><div id="nemoSessionDropdown" class="nemo-session-dropdown" role="dialog" aria-label="Historia sesji" data-i18n-aria-label="session_drawer_aria" hidden><div class="nemo-session-drawer-head"><strong data-i18n="session_drawer_title">HISTORIA SESJI</strong><button id="nemoSessionClose" type="button" aria-label="Zamknij sesje" data-i18n-aria-label="session_drawer_close">×</button></div></div><div id="nemoBrandActions"></div></div>',
   '<nav class="nemo-top-pill nemo-mode-pill" aria-label="Główna nawigacja" data-i18n-aria-label="main_nav_aria"><div id="nemoModeMount"></div><button id="nemoSubagentsNavBtn" type="button" class="nemo-nav-extra"><span class="material-symbols-outlined">hub</span><span data-i18n="view_subagents">Subagenci</span><span id="nemoSubagentCount">0</span></button><button id="nemoAutomationsNavBtn" type="button" class="nemo-nav-extra"><span class="material-symbols-outlined">account_tree</span><span data-i18n="view_automations">Automatyzacje</span></button></nav>',
   '<div class="nemo-top-pill nemo-system-pill"><span class="nemo-telemetry-readout"><i class="nemo-live-dot"></i><span id="nemoTelemetryText" data-i18n="system_ready">SYSTEM READY</span></span><span class="nemo-pill-separator"></span><div id="nemoModelMount"></div><div id="nemoStatusMount"></div><div id="nemoEnvironmentMount"></div><div id="nemoTimerMount"></div><div id="nemoTakeoverMount"></div><div id="nemoPreviewMount"></div><div id="nemoSettingsMount"></div></div>'
  ].join('');
  top.replaceWith(shell);move(r.sidebarToggleTop,sidebar);
  move(r.access,document.querySelector('.composer-tools-row'));move(r.session,shell.querySelector('#nemoSessionTrigger'));move(r.views,shell.querySelector('#nemoModeMount'));
  if(el('chatViewBtn')){el('chatViewBtn').setAttribute('data-i18n','view_ops');el('chatViewBtn').textContent=nt('view_ops','Operacje');}
  if(el('analyticsViewBtn')){el('analyticsViewBtn').setAttribute('data-i18n','view_analytics');el('analyticsViewBtn').textContent=nt('view_analytics','Analityka');}
  move(r.model,shell.querySelector('#nemoModelMount'));move(r.status,shell.querySelector('#nemoStatusMount'));move(r.environment,shell.querySelector('#nemoEnvironmentMount'));move(r.timer,shell.querySelector('#nemoTimerMount'));move(r.takeover,shell.querySelector('#nemoTakeoverMount'));move(r.preview,shell.querySelector('#nemoPreviewMount'));move(r.settings,shell.querySelector('#nemoSettingsMount'));
  if(r.search||r.sessions){const dd=el('nemoSessionDropdown');move(r.newSession,dd);move(r.search,dd);move(r.sessions,dd);document.body.appendChild(el('nemoSessionBackdrop'));document.body.appendChild(dd);}
  const settingsMount=shell.querySelector('#nemoSettingsMount');
  if(settingsMount&&!el('nemoQuickControlsBtn')){
   const qBtn=document.createElement('button');qBtn.id='nemoQuickControlsBtn';qBtn.type='button';qBtn.className='nemo-icon-action nemo-quick-controls-btn';
   qBtn.setAttribute('aria-expanded','false');qBtn.setAttribute('aria-controls','nemoQuickControlsPopover');
   qBtn.setAttribute('aria-label',nt('quick_controls_btn','Szybkie ustawienia'));qBtn.setAttribute('data-i18n-aria-label','quick_controls_btn');
   qBtn.title=nt('quick_controls_title','Szybkie ustawienia (PL/EN, zgody, schowek, filtr domen)');qBtn.setAttribute('data-i18n-title','quick_controls_title');
   qBtn.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h16"/><circle cx="9" cy="6" r="2"/><circle cx="15" cy="12" r="2"/><circle cx="10" cy="18" r="2"/></svg><i id="nemoQuickControlsDot" class="nemo-qc-dot" hidden aria-hidden="true"></i>';
   settingsMount.insertBefore(qBtn,r.settings||null);
  }
  const mission=document.createElement('section');mission.id='nemoMissionStage';mission.className='nemo-mission-stage';
  mission.innerHTML=[
   '<div class="nemo-mission-card"><div class="nemo-orbital-core"><svg viewBox="0 0 112 112" aria-hidden="true"><circle cx="56" cy="56" r="53"/><circle cx="56" cy="56" r="45"/><circle cx="56" cy="56" r="38"/></svg><img src="/static/nemo-mask-logo.jpg" alt="Anonymous mask"></div>',
   '<div class="nemo-mission-copy"><div class="nemo-mission-meta"><span class="nemo-mission-tag" data-i18n="mission_tag">RDZEŃ OPERACYJNY</span><span id="nemoMissionSession" data-i18n="mission_local_session">SESJA LOKALNA</span><span id="nemoMissionStatus"><i class="nemo-live-dot"></i> ONLINE</span></div><h1 id="nemoMissionTitle" data-i18n="mission_title_ready">Nemo gotowy do działania</h1><p id="nemoMissionText" data-i18n="mission_text_ready">Wydaj polecenie. Nemo wykona zadanie w ramach wybranego poziomu dostępu.</p><svg class="nemo-waveform" viewBox="0 0 400 14" preserveAspectRatio="none" aria-hidden="true"><path d="M0 7 C40 1 70 13 110 7 S180 13 220 7 S290 13 330 7 S380 11 400 7"/><path d="M0 7 C50 12 90 2 140 7 S230 2 280 7 S365 2 400 7"/></svg></div></div>',
   '<aside class="nemo-telemetry-card"><div class="nemo-telemetry-head"><strong><span class="material-symbols-outlined">terminal</span> <span data-i18n="trace_head">Ślad wykonania</span></strong><span id="nemoTraceStatus" data-i18n="status_trace_waiting">OCZEKIWANIE</span></div><div id="nemoTelemetryMount"></div></aside>'
  ].join('');
  const panel=el('browserPreviewPanel'),chat=el('chat'),composer=document.querySelector('.composer');
  const analyticsView=el('analytics-view');
  const subView=document.createElement('section');subView.id='nemoSubagentsView';subView.hidden=true;
  subView.innerHTML=[
   '<header class="nemo-page-banner"><div class="nemo-page-avatar"><img src="/static/nemo-mask-logo.jpg" alt="Anonymous mask"></div><div><span class="nemo-page-kicker" data-i18n="subagents_banner_kicker">ORKIESTRACJA · KONTEKSTY IZOLOWANE</span><h1 data-i18n="view_subagents">Subagenci</h1><p data-i18n="subagents_banner_desc">Rzeczywisty stan delegowanych zadań i ich wyników.</p></div><div class="nemo-page-banner-stat"><strong id="nemoSubagentLiveCount">0</strong><span data-i18n="subagents_banner_stat">aktywnych / dostępnych</span></div></header>',
   '<div class="nemo-subagents-layout"><section class="nemo-subagents-list-card"><div class="nemo-page-section-head"><h2><span class="material-symbols-outlined">hub</span> <span data-i18n="subagents_delegated_head">Agenci delegowani</span></h2><span class="nemo-live-label"><i class="nemo-live-dot"></i> LIVE</span></div><div id="nemoSubagentsContent"></div></section><aside class="nemo-orchestration-card"><h2 data-i18n="subagents_tree_head">Drzewo orkiestracji</h2><div class="nemo-orchestrator-root"><span class="material-symbols-outlined">psychology</span><div><strong>Nemo</strong><small data-i18n="subagents_main_orch">Orkiestrator główny</small></div><span class="nemo-state-pill" data-i18n="subagents_state_active">AKTYWNY</span></div><div class="nemo-orchestration-branches" id="nemoOrchestrationBranches"><p data-i18n="subagents_none_active">Brak aktywnych subagentów.</p></div><div class="nemo-isolation-note"><span class="material-symbols-outlined">shield_lock</span><span data-i18n="subagents_isolation_note">Subagenci korzystają z izolowanych kontekstów. Zmiany w plikach pozostają w kopii roboczej do zatwierdzenia.</span></div></aside></div>'
  ].join('');
  const automationsView=document.createElement('section');automationsView.id='nemoAutomationsView';automationsView.hidden=true;
  automationsView.innerHTML=[
   '<header class="nemo-page-banner"><div class="nemo-page-avatar"><img src="/static/nemo-mask-logo.jpg" alt="Anonymous mask"></div><div><span class="nemo-page-kicker" data-i18n="auto_kicker">AUTOMATYZACJE · CENTRUM PRZEPŁYWÓW</span><h1 data-i18n="auto_title">Automatyzacje</h1><p data-i18n="auto_desc">Panel harmonogramów i sekwencji zadań.</p></div><div class="nemo-page-banner-stat"><strong>—</strong><span data-i18n="auto_saved_count">zapisane przepływy</span></div></header>',
   '<div class="nemo-automation-layout"><section class="nemo-automation-pipeline"><div class="nemo-page-section-head"><h2><span class="material-symbols-outlined">account_tree</span> <span data-i18n="auto_pipeline_head">Sekwencja przepływu</span></h2><span class="nemo-state-pill">—</span></div><div class="nemo-empty-workflow"><span class="material-symbols-outlined">schema</span><strong data-i18n="auto_empty_title">Brak skonfigurowanych automatyzacji</strong><p data-i18n="auto_empty_desc">Utwórz monitoring strony, harmonogram przepisu przeglądarkowego albo zadanie agenta.</p></div></section><aside class="nemo-automation-inspector"><h2 data-i18n="auto_inspector_head">Inspektor przepływu</h2><div class="nemo-empty-inspector"><span class="material-symbols-outlined">tune</span><p data-i18n="auto_inspector_empty">Wybierz przepływ, aby zobaczyć szczegóły, ostatni wynik i historię.</p></div></aside></div>'
  ].join('');
  if(analyticsView)main.insertBefore(subView,analyticsView.nextSibling);
  if(analyticsView)main.insertBefore(automationsView,subView.nextSibling);
  const existingSubagents=el('nemo-preview-subagents-pane');
  const previewSubagents=()=>{
   if(existingSubagents&&panel&&existingSubagents.parentElement!==panel){
    const anchor=el('nemo-preview-thoughts-pane')||el('nemo-preview-desktop-pane');
    if(anchor&&anchor.parentElement===panel)panel.insertBefore(existingSubagents,anchor);else panel.appendChild(existingSubagents);
   }
  };
  const pageSubagents=()=>{
   const destination=el('nemoSubagentsContent');
   if(existingSubagents&&destination&&existingSubagents.parentElement!==destination){move(existingSubagents,destination);existingSubagents.hidden=false;}
  };
  const refreshSubagentOverview=()=>{const list=el('nemo-preview-subagent-list'),count=el('nemo-preview-active-count'),dest=el('nemoOrchestrationBranches');if(dest){dest.replaceChildren();const entries=list?[...list.children].filter(n=>n.textContent.trim()):[];if(!entries.length){const p=document.createElement('p');p.textContent=nt('subagents_none_active','Brak aktywnych subagentów.');dest.appendChild(p);}else entries.forEach((entry,i)=>{const row=document.createElement('div');row.className='nemo-orchestration-node';row.textContent='├─ '+(entry.textContent.trim().slice(0,110)||('Subagent '+(i+1)));dest.appendChild(row);});}if(el('nemoSubagentLiveCount'))el('nemoSubagentLiveCount').textContent=count?.textContent||String(list?.children.length||0);};
  const syncSpecialNavActive=active=>{
   const map={chat:'chatViewBtn',analytics:'analyticsViewBtn',subagents:'nemoSubagentsNavBtn',automations:'nemoAutomationsNavBtn'};
   Object.entries(map).forEach(([k,id])=>{const b=el(id);if(!b)return;const on=k===active;b.classList.toggle('active',on);b.setAttribute('aria-pressed',String(on));});
  };
  const closeSpecial=(nextView)=>{previewSubagents();main.classList.remove('spatial-special-open');subView.hidden=true;automationsView.hidden=true;if(mission)mission.hidden=true;[el('nemo-output-heading'),chat,el('nemoBrowserStrip'),composer].filter(Boolean).forEach(n=>n.hidden=false);if(analyticsView)analyticsView.hidden=true;if(nextView==='analytics'||nextView==='chat')syncSpecialNavActive(nextView);window.NemoUx?.refresh?.();};
  const openSpecial=view=>{main.classList.remove('analytics-open');main.classList.add('spatial-special-open');[mission,el('nemo-output-heading'),chat,el('nemoBrowserStrip'),composer].filter(Boolean).forEach(n=>n.hidden=true);if(analyticsView)analyticsView.hidden=true;subView.hidden=view!=='subagents';automationsView.hidden=view!=='automations';syncSpecialNavActive(view);if(view==='subagents'){pageSubagents();refreshSubagentOverview();}else previewSubagents();if(view==='automations')window.NemoAutomations?.open();};
  document.querySelectorAll('[data-preview-tab]').forEach(button=>button.addEventListener('click',previewSubagents,{capture:true}));
  el('nemoSubagentsNavBtn')?.addEventListener('click',()=>openSpecial('subagents'));
  el('nemoAutomationsNavBtn')?.addEventListener('click',()=>openSpecial('automations'));
  el('chatViewBtn')?.addEventListener('click',()=>closeSpecial('chat'));
  el('analyticsViewBtn')?.addEventListener('click',()=>closeSpecial('analytics'));
  el('newSessionBtn')?.addEventListener('click',()=>closeSpecial('chat'));
  el('sessionsList')?.addEventListener('click',()=>closeSpecial('chat'));
  syncSpecialNavActive('chat');
  const subObserver=new MutationObserver(refreshSubagentOverview);if(el('nemo-preview-subagent-list'))subObserver.observe(el('nemo-preview-subagent-list'),{childList:true,subtree:true,characterData:true});

  const welcome=el('welcomeScreen');if(welcome&&!chat.querySelector('.msg'))welcome.style.display='flex';
  main.insertBefore(mission,panel||chat);move(r.activity,mission.querySelector('#nemoTelemetryMount'));
  if(chat){const h=document.createElement('div');h.id='nemo-output-heading';h.className='nemo-output-heading';h.innerHTML='<span class="material-symbols-outlined">dataset</span><div><strong data-i18n="output_heading_title">Wyniki i komunikacja</strong><small data-i18n="output_heading_sub">RAPORTY · ODPOWIEDZI · NARZĘDZIA</small></div><span class="nemo-output-live"><i class="nemo-live-dot"></i> LIVE</span>';main.insertBefore(h,chat);}
  if(composer){
   const optionTools=document.querySelector('.composer-tools-row'),options=r.mobileOptions;
   if(optionTools&&!el('nemoOptionsPanel')){
    const sheet=document.createElement('section');sheet.id='nemoOptionsPanel';sheet.className='nemo-options-panel';sheet.setAttribute('aria-label',nt('options_panel_aria','Opcje kompozytora'));sheet.setAttribute('data-i18n-aria-label','options_panel_aria');
    const head=document.createElement('div');head.className='nemo-options-head';head.innerHTML='<strong data-i18n="mobile_options">Opcje</strong><button id="nemoOptionsClose" type="button" aria-label="Zamknij opcje" data-i18n-aria-label="options_close">×</button>';
    sheet.appendChild(head);optionTools.parentNode.insertBefore(sheet,optionTools);sheet.appendChild(optionTools);
    if(options){options.setAttribute('aria-controls','nemoOptionsPanel');options.setAttribute('aria-expanded','false');options.textContent=nt('options_btn_thinking','Opcje · Myślenie');composer.insertBefore(options,sheet);}
   }
   const strip=document.createElement('section');strip.id='nemoBrowserStrip';strip.className='nemo-browser-strip';strip.innerHTML='<div class="nemo-browser-left"><span class="material-symbols-outlined">language</span><div><strong id="nemoBrowserEngine" data-i18n="preview_browser_strip_title">Przeglądarka robocza</strong><small id="nemoBrowserState" data-i18n="preview_browser_strip_checking">Stan połączenia: sprawdzanie</small></div><span class="nemo-pill-separator"></span><span class="material-symbols-outlined">lock</span><span id="nemoBrowserAddress" data-i18n="preview_no_page">Brak aktywnej strony</span></div><button type="button" id="nemoBrowserOpenBtn"><span class="material-symbols-outlined">open_in_full</span> <span data-i18n="preview_btn_title">Podgląd przeglądarki</span></button>';main.insertBefore(strip,composer);
   const tools=document.querySelector('.composer-tools-row');if(tools){const access=tools.querySelector('.topbar-select-label');if(access)access.classList.add('nemo-dock-access');const extra=document.createElement('span');extra.className='nemo-dock-token-readout';extra.innerHTML='<span class="material-symbols-outlined">memory</span><span id="nemoDockTokenText" data-i18n="ctx_local_label">KONTEKST LOKALNY</span>';tools.appendChild(extra);
    if(!el('nemoSiteFilterBadge')){
     const sfBadge=document.createElement('button');sfBadge.id='nemoSiteFilterBadge';sfBadge.type='button';sfBadge.className='nemo-site-filter-badge';sfBadge.hidden=true;
     sfBadge.setAttribute('data-i18n-title','site_filter_badge_title');sfBadge.title=nt('site_filter_badge_title','Aktywny filtr domen — kliknij, aby zmienić');
     sfBadge.addEventListener('click',()=>window.openSettings?.('site-filter'));
     tools.appendChild(sfBadge);
    }
   }}
  const nav=el('nemoModeMount')?.parentElement,subBtn=el('nemoSubagentsNavBtn'),autoBtn=el('nemoAutomationsNavBtn'),analyticsBtn=el('analyticsViewBtn');if(nav&&subBtn&&analyticsBtn)nav.insertBefore(analyticsBtn,autoBtn);if(subBtn)subBtn.innerHTML='<span data-i18n="view_subagents">'+nt('view_subagents','Subagenci')+'</span><span id="nemoSubagentCount">0</span>';if(autoBtn){autoBtn.setAttribute('data-i18n','view_automations');autoBtn.textContent=nt('view_automations','Automatyzacje');}
  const trigger=el('nemoSessionTrigger'),dd=el('nemoSessionDropdown'),sessionBackdrop=el('nemoSessionBackdrop');
  const closeSessions=(restore=true)=>{if(!dd)return;dd.hidden=true;sessionBackdrop.hidden=true;shell.classList.remove('nemo-sessions-open');trigger?.setAttribute('aria-expanded','false');if(restore)trigger?.focus();};
  window.nemoCloseSessions=closeSessions;
  const positionSessions=()=>{if(!dd||dd.hidden||!trigger)return;const mobile=mobileShellMedia.matches;const r=trigger.getBoundingClientRect();if(mobile){dd.style.top='env(safe-area-inset-top)';dd.style.left='0px';dd.style.right='auto';dd.style.bottom='env(safe-area-inset-bottom)';dd.style.width='min(88vw,360px)';}else{dd.style.top=Math.max(8,Math.min(window.innerHeight-180,r.bottom+8))+'px';dd.style.left=Math.max(8,Math.min(window.innerWidth-368,r.left))+'px';dd.style.right='auto';dd.style.bottom='auto';dd.style.width='min(360px,calc(100vw - 24px))';}};
  const openSessions=()=>{if(!dd)return;window.nemoCloseEnvironment?.();closeQuickControls?.(false);closeOptions?.(false);document.getElementById('nemo-ctx-details')&&(document.getElementById('nemo-ctx-details').hidden=true);document.getElementById('nemo-ctx-summary')?.setAttribute('aria-expanded','false');window.NemoCommandPalette?.close();dd.hidden=false;sessionBackdrop.hidden=false;shell.classList.add('nemo-sessions-open');trigger?.setAttribute('aria-expanded','true');positionSessions();el('nemoSessionClose')?.focus();};
  trigger?.addEventListener('click',e=>{e.preventDefault();e.stopPropagation();dd?.hidden?openSessions():closeSessions(false);});
  el('nemoSessionClose')?.addEventListener('click',()=>closeSessions());
  sessionBackdrop?.addEventListener('click',()=>closeSessions());
  el('sessionsList')?.addEventListener('click',()=>closeSessions());
  el('newSessionBtn')?.addEventListener('click',()=>closeSessions());
  document.addEventListener('pointerdown',e=>{if(!dd?.hidden&&!dd.contains(e.target)&&!trigger?.contains(e.target))closeSessions(false);},true);
  window.addEventListener('resize',positionSessions,{passive:true});window.addEventListener('scroll',positionSessions,{passive:true,capture:true});
  const options=el('mobileOptionsBtn'),optionsPanel=el('nemoOptionsPanel');
  const syncOptionsPanelOffset=()=>{
   if(!optionsPanel||!composer||!composer.classList.contains('nemo-options-open'))return;
   const rect=composer.getBoundingClientRect();
   const vh=window.innerHeight||document.documentElement.clientHeight||0;
   const gap=8;
   const bottomPx=Math.max(gap,Math.round(vh-rect.top+gap));
   const maxH=Math.max(120,Math.round(rect.top-gap-56));
   optionsPanel.style.bottom=bottomPx+'px';
   optionsPanel.style.maxHeight=Math.min(340,maxH)+'px';
  };
  const closeOptions=(restore=true)=>{composer?.classList.remove('nemo-options-open');options?.setAttribute('aria-expanded','false');if(restore)options?.focus();};
  options?.addEventListener('click',()=>{const open=!composer.classList.contains('nemo-options-open');composer.classList.toggle('nemo-options-open',open);options.setAttribute('aria-expanded',String(open));if(open){syncOptionsPanelOffset();el('nemoOptionsClose')?.focus();}});
  el('nemoOptionsClose')?.addEventListener('click',()=>closeOptions());
  document.addEventListener('pointerdown',e=>{if(composer?.classList.contains('nemo-options-open')&&!e.target.closest('#nemoOptionsPanel')&&!e.target.closest('#mobileOptionsBtn'))closeOptions(false);});
  if(typeof ResizeObserver!=='undefined'&&composer){new ResizeObserver(()=>syncOptionsPanelOffset()).observe(composer);}
  window.addEventListener('resize',syncOptionsPanelOffset,{passive:true});
  const syncThinkingLabel=()=>{const q=el('thinkingQuickLevel');if(!q)return;const names={off:nt('thinking_short_off','Wył.'),auto:'Auto',low:nt('thinking_low','Niski'),medium:nt('thinking_medium','Średni'),high:nt('thinking_high','Wysoki'),max:nt('thinking_short_max','Maks.')};Array.from(q.options).forEach(opt=>{if(names[opt.value])opt.textContent=names[opt.value];});if(!q.value||!q.querySelector('option:checked'))q.value='auto';if(options)options.textContent=nt('options_btn_prefix','Opcje • ')+(names[q.value]||q.value||'Auto');q.setAttribute('aria-label',nt('thinking_quick_label','Myślenie')+' — '+(names[q.value]||q.value||'Auto'));};
  el('thinkingQuickLevel')?.addEventListener('change',syncThinkingLabel);el('thinkingLevel')?.addEventListener('change',syncThinkingLabel);document.addEventListener('nemo-thinking-level-sync',syncThinkingLabel);syncThinkingLabel();

  /* Quick Controls portalled popover — 1-click access to frequent settings, synced bidirectionally with /api/settings */
  const qcBtn=el('nemoQuickControlsBtn');
  let qcPop=el('nemoQuickControlsPopover');
  if(!qcPop){
   qcPop=document.createElement('section');
   qcPop.id='nemoQuickControlsPopover';qcPop.className='nemo-quick-popover';qcPop.hidden=true;
   qcPop.setAttribute('role','dialog');qcPop.setAttribute('aria-modal','false');
   qcPop.setAttribute('aria-label',nt('quick_controls_btn','Szybkie ustawienia'));qcPop.setAttribute('data-i18n-aria-label','quick_controls_btn');
   qcPop.innerHTML=[
    '<div class="nemo-qc-head"><strong data-i18n="quick_controls_btn">Szybkie ustawienia</strong><button id="nemoQuickControlsClose" type="button" aria-label="Zamknij szybkie ustawienia" data-i18n-aria-label="quick_controls_close">×</button></div>',
    '<div class="nemo-qc-row"><span data-i18n="quick_controls_lang">Język interfejsu</span><button id="nemoQuickLangBtn" type="button" class="small nemo-qc-lang-btn">PL → EN</button></div>',
    '<label class="nemo-qc-toggle" for="nemoQuickSubagents"><span data-i18n="quick_controls_subagents">Subagenci (delegacja)</span><input id="nemoQuickSubagents" type="checkbox" /></label>',
    '<label class="nemo-qc-toggle" for="nemoQuickAskRisky"><span data-i18n="quick_controls_ask_risky">Pytaj przed ryzykownymi akcjami</span><input id="nemoQuickAskRisky" type="checkbox" /></label>',
    '<label class="nemo-qc-toggle" for="nemoQuickClipboard"><span><span data-i18n="quick_controls_clipboard">Narzędzie schowka (clipboard)</span><small data-i18n="quick_controls_clipboard_note">Opt-in — zmienia prefiks narzędzi (cache KV)</small></span><input id="nemoQuickClipboard" type="checkbox" /></label>',
    '<label class="nemo-qc-toggle" for="nemoQuickStorageRead"><span data-i18n="quick_controls_storage">Odczyt cookies/storage (eval_js)</span><input id="nemoQuickStorageRead" type="checkbox" /></label>',
    '<div class="nemo-qc-row nemo-qc-filter-row"><div><span data-i18n="quick_controls_site_filter">Filtr domen</span><small id="nemoQuickSiteFilterStatus"></small></div><button id="nemoQuickSiteFilterEdit" type="button" class="small" data-i18n="quick_controls_filter_edit">Konfiguruj…</button></div>',
    '<div class="nemo-qc-foot"><button id="nemoQuickOpenSettings" type="button" class="small primary" data-i18n="quick_controls_open_settings">Wszystkie ustawienia…</button></div>'
   ].join('');
   document.body.appendChild(qcPop);
  }
  const syncQuickControls=()=>{
   const curLang=(window.nemoGetLang?window.nemoGetLang():'pl');
   const langBtn=el('nemoQuickLangBtn');
   if(langBtn)langBtn.textContent=curLang==='en'?'EN → PL':'PL → EN';
   const syncBox=(qid,sid)=>{const q=el(qid),s=el(sid);if(q&&s)q.checked=!!s.checked;};
   syncBox('nemoQuickSubagents','subagentsEnabled');
   syncBox('nemoQuickAskRisky','askBeforeRisky');
   syncBox('nemoQuickClipboard','enableClipboardTool');
   syncBox('nemoQuickStorageRead','allowBrowserSessionStorageRead');
   const sfMode=el('siteFilterMode')?.value||'off';
   const sfDomains=(el('siteFilterDomains')?.value||'').split(/\r?\n/).map(x=>x.trim()).filter(Boolean);
   const sfCount=sfDomains.length;
   const sfLabel=sfMode==='blacklist'?nt('quick_controls_filter_blacklist',{n:sfCount},'Czarna lista ('+sfCount+')'):(sfMode==='whitelist'?nt('quick_controls_filter_whitelist',{n:sfCount},'Biała lista ('+sfCount+')'):nt('quick_controls_filter_off','Wyłączony'));
   const sfEl=el('nemoQuickSiteFilterStatus');if(sfEl)sfEl.textContent=sfLabel;
   const sfBadge=el('nemoSiteFilterBadge');
   if(sfBadge){
    const active=sfMode==='blacklist'||sfMode==='whitelist';
    sfBadge.hidden=!active;
    if(active){
     const modeTxt=sfMode==='blacklist'?nt('site_filter_badge_blacklist',{n:sfCount},'Czarna lista ('+sfCount+')'):nt('site_filter_badge_whitelist',{n:sfCount},'Biała lista ('+sfCount+')');
     sfBadge.textContent=nt('site_filter_active_badge',{mode:modeTxt},'Filtr: '+modeTxt);
     sfBadge.classList.toggle('is-whitelist',sfMode==='whitelist');
    }
   }
   const dot=el('nemoQuickControlsDot');
   if(dot){
    const clipOn=!!el('enableClipboardTool')?.checked;
    const storOn=!!el('allowBrowserSessionStorageRead')?.checked;
    const filterOn=sfMode==='blacklist'||sfMode==='whitelist';
    dot.hidden=!(clipOn||storOn||filterOn);
   }
  };
  const placeQuickPopover=()=>{
   if(!qcPop||qcPop.hidden||!qcBtn)return;
   const r=qcBtn.getBoundingClientRect(),vw=window.innerWidth||document.documentElement.clientWidth,vh=window.innerHeight||document.documentElement.clientHeight;
   const width=Math.min(340,Math.max(240,vw-16));
   const maxH=Math.max(160,vh-16);
   qcPop.style.width=width+'px';
   qcPop.style.maxHeight=maxH+'px';
   const h=Math.min(qcPop.offsetHeight||qcPop.scrollHeight||0,maxH);
   const left=Math.max(8,Math.min(vw-width-8,r.right-width));
   const top=Math.max(8,Math.min(vh-h-8,r.bottom+8));
   qcPop.style.left=left+'px';qcPop.style.top=top+'px';
  };
  const closeQuickControls=(restore=false)=>{if(!qcPop||qcPop.hidden)return;qcPop.hidden=true;qcBtn?.setAttribute('aria-expanded','false');if(restore)qcBtn?.focus();};
  const openQuickControls=()=>{if(!qcPop)return;closeSessions(false);window.nemoCloseEnvironment?.();window.nemoCloseAttachmentMenu?.();closeOptions?.(false);const ctx=el('nemo-ctx-details');if(ctx)ctx.hidden=true;el('nemo-ctx-summary')?.setAttribute('aria-expanded','false');window.NemoCommandPalette?.close();syncQuickControls();qcPop.hidden=false;qcBtn?.setAttribute('aria-expanded','true');placeQuickPopover();el('nemoQuickControlsClose')?.focus();};
  qcBtn?.addEventListener('click',e=>{e.preventDefault();e.stopPropagation();qcPop.hidden?openQuickControls():closeQuickControls(false);});
  el('nemoQuickControlsClose')?.addEventListener('click',()=>closeQuickControls(true));
  document.addEventListener('pointerdown',e=>{if(qcPop&&!qcPop.hidden&&!qcPop.contains(e.target)&&!qcBtn?.contains(e.target))closeQuickControls(false);});
  window.addEventListener('resize',placeQuickPopover,{passive:true});
  el('nemoQuickLangBtn')?.addEventListener('click',async()=>{
   const cur=window.nemoGetLang?window.nemoGetLang():'pl';
   const next=cur==='en'?'pl':'en';
   if(window.nemoSetQuickLanguage)await window.nemoSetQuickLanguage(next);
   else{const s=el('uiLang');if(s){s.value=next;s.dispatchEvent(new Event('change',{bubbles:true}));}}
   syncQuickControls();
  });
  [['nemoQuickSubagents','subagents_enabled','subagentsEnabled','quick_controls_subagents'],
   ['nemoQuickAskRisky','ask_before_risky','askBeforeRisky','quick_controls_ask_risky'],
   ['nemoQuickClipboard','enable_clipboard_tool','enableClipboardTool','quick_controls_clipboard'],
   ['nemoQuickStorageRead','allow_browser_session_storage_read','allowBrowserSessionStorageRead','quick_controls_storage']].forEach(([qid,key,sid,lk])=>{
   el(qid)?.addEventListener('change',async e=>{
    const val=!!e.target.checked;
    if(window.nemoApplyQuickPatch){
     const ok=await window.nemoApplyQuickPatch({[key]:val},nt(lk,key));
     if(!ok)e.target.checked=!val;
    }else{const s=el(sid);if(s){s.checked=val;s.dispatchEvent(new Event('change',{bubbles:true}));}}
    syncQuickControls();
   });
  });
  el('nemoQuickSiteFilterEdit')?.addEventListener('click',()=>{closeQuickControls(false);window.openSettings?.('site-filter');});
  el('nemoQuickOpenSettings')?.addEventListener('click',()=>{closeQuickControls(false);window.openSettings?.('model');});
  window.nemoSyncQuickControls=syncQuickControls;window.nemoCloseQuickControls=closeQuickControls;
  ['subagentsEnabled','askBeforeRisky','enableClipboardTool','allowBrowserSessionStorageRead','siteFilterMode','siteFilterDomains'].forEach(id=>{
   el(id)?.addEventListener('change',syncQuickControls);
  });
  syncQuickControls();

  document.addEventListener('keydown',e=>{if(e.key==='Escape'){if(qcPop&&!qcPop.hidden){e.preventDefault();e.stopImmediatePropagation();closeQuickControls(true);}else if(dd&&!dd.hidden){e.preventDefault();e.stopImmediatePropagation();closeSessions();}else if(composer?.classList.contains('nemo-options-open')){e.preventDefault();closeOptions();}}});
  // One shared responsive query for the mobile shell, including low landscape iPhones.
  const mobileShellQuery='(max-width: 760px), (max-width: 980px) and (max-height: 520px) and (orientation: landscape)';
  const mobileShellMedia=window.matchMedia(mobileShellQuery);
  const narrowInputMedia=window.matchMedia('(max-width: 480px)');
  const syncMobilePlaceholder=()=>{
   const inp=el('input');if(!inp)return;
   const revisePh=nt('input_placeholder_revise_plan','Napisz, co zmienić w planie…');
   if(inp.placeholder===revisePh)return;
   inp.placeholder=narrowInputMedia.matches?nt('input_placeholder_mobile','Napisz do Nemo…'):nt('input_placeholder','Napisz wiadomość do Nemo...');
  };
  narrowInputMedia.addEventListener?.('change',syncMobilePlaceholder);
  // iOS WebKit: visualViewport resize only; rAF batches height updates. Never follow scroll or move body.
  const syncVisualViewport=()=>{
   const rootStyle=document.documentElement.style;
   if(!mobileShellMedia.matches||!window.visualViewport){rootStyle.removeProperty('--nemo-visual-height');return;}
   rootStyle.setProperty('--nemo-visual-height',Math.round(window.visualViewport.height)+'px');
  };
  mobileShellMedia.addEventListener?.('change',syncVisualViewport);
  if(window.visualViewport){let viewportFrame=0;window.visualViewport.addEventListener('resize',()=>{
   if(viewportFrame)cancelAnimationFrame(viewportFrame);
   viewportFrame=requestAnimationFrame(()=>{viewportFrame=0;syncVisualViewport();syncOptionsPanelOffset();placeQuickPopover();});
  },{passive:true});}
  syncVisualViewport();syncMobilePlaceholder();
  el('nemoBrowserOpenBtn')?.addEventListener('click',()=>el('browserPreviewBtn')?.click());
  const syncDraftMission=()=>{const v=(el('input')?.value||'').trim();if(el('nemoMissionTitle'))el('nemoMissionTitle').textContent=v?nt('mission_title_draft','Nowa dyrektywa przygotowana'):nt('mission_title_ready','Nemo gotowy do działania');if(el('nemoMissionText'))el('nemoMissionText').textContent=v?v.slice(0,220):nt('mission_text_ready','Wydaj polecenie. Nemo wykona zadanie w ramach wybranego poziomu dostępu.');};
  const mirror=()=>{const s=el('browserStatus'),e=el('environmentEngineName'),a=el('browserAddressText'),st=el('statusText'),ti=el('taskTimer'),ss=el('sessionInfo');
   if(el('nemoBrowserState')&&s)el('nemoBrowserState').textContent=s.textContent||nt('preview_browser_strip_checking','Stan połączenia: sprawdzanie');if(el('nemoBrowserEngine')&&e)el('nemoBrowserEngine').textContent=e.textContent||nt('preview_browser_strip_title','Przeglądarka robocza');if(el('nemoBrowserAddress')&&a)el('nemoBrowserAddress').textContent=a.textContent||nt('preview_no_page','Brak aktywnej strony');if(st){const stTxt=(st.textContent||'').trim();if(st.title!==stTxt)st.title=stTxt;if(el('nemoTelemetryText'))el('nemoTelemetryText').textContent=stTxt.toUpperCase();}if(el('nemoTraceStatus'))el('nemoTraceStatus').textContent=window.__nemoBusy?nt('status_trace_running','W TOKU'):nt('status_trace_ready','GOTOWY');if(el('nemoMissionSession')){el('nemoMissionSession').textContent=(ss&&ss.textContent.trim())?ss.textContent.trim().toUpperCase():nt('mission_local_session','SESJA LOKALNA');}if(el('nemoMissionStatus'))el('nemoMissionStatus').innerHTML=window.__nemoBusy?'<i class="nemo-live-dot"></i> '+nt('status_executing','WYKONYWANIE'):'<i class="nemo-live-dot"></i> '+nt('status_online','ONLINE');if(el('nemoDockTokenText')){el('nemoDockTokenText').textContent=(ti&&ti.textContent.trim())?(nt('ctx_task_time_prefix','CZAS ZADANIA · ')+ti.textContent.trim()):nt('ctx_local_label','KONTEKST LOKALNY');}};
  const obs=new MutationObserver(mirror);[el('browserStatus'),el('environmentEngineName'),el('browserAddressText'),el('statusText'),el('taskTimer'),el('sessionInfo')].filter(Boolean).forEach(n=>obs.observe(n,{subtree:true,childList:true,characterData:true,attributes:true}));
  el('input')?.addEventListener('input',syncDraftMission);
  el('sendBtn')?.addEventListener('click',()=>{window.__nemoBusy=true;mirror();});el('stopBtn')?.addEventListener('click',()=>{window.__nemoBusy=false;mirror();});
  window.addEventListener('nemo-language-change',()=>{
   syncThinkingLabel();
   refreshSubagentOverview();
   syncDraftMission();
   syncQuickControls();
   syncMobilePlaceholder();
   mirror();
   if(el('chatViewBtn'))el('chatViewBtn').textContent=nt('view_ops','Operacje');
   if(el('analyticsViewBtn'))el('analyticsViewBtn').textContent=nt('view_analytics','Analityka');
  });
  hydrateIcons(document);mirror();
 }
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init,{once:true});else init();
})();