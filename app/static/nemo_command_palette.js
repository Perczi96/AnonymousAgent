/* Nemo Command Palette — local UI actions only; no API or backend changes. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const nt = (k, v, f) => (window.nemoT ? window.nemoT(k, v, f) : (typeof v === 'string' ? v : f || k));
  const normalize = (value) => String(value || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLocaleLowerCase(window.nemoFmtLocale ? window.nemoFmtLocale() : 'pl-PL');
  let overlay, input, list, status, dialogTitle, dialogEl, closeBtn, activeIndex = 0, commands = [], previousFocus = null;

  function makeCommand(label, group, run, state, keywords, id) {
    return { id: id || '', label, group, run, state: state || (() => ''), keywords: keywords || '' };
  }
  function click(id) { const el = $(id); if (!el) return false; el.click(); return true; }
  function toggleCheckbox(id) { const el = $(id); if (!el || el.disabled) return false; el.click(); return true; }
  const SETTINGS_TAB_I18N = {
    model: 'settings_tab_model',
    instr: 'settings_tab_instr',
    skills: 'settings_tab_skills',
    mcp: 'settings_tab_mcp',
    memory: 'settings_tab_memory',
    subagents: 'settings_tab_subagents',
    'site-filter': 'settings_tab_site_filter',
    app: 'settings_tab_app'
  };
  function addSettingsTab(label, tab) {
    const i18nKey = SETTINGS_TAB_I18N[tab];
    const localized = i18nKey ? nt(i18nKey, label) : label;
    return makeCommand(nt('cmd_settings_prefix', 'Ustawienia: ') + localized, nt('cmd_grp_settings', 'Ustawienia'), () => window.openSettings?.(tab), null, 'ustawienia konfiguracja settings ' + label + ' ' + tab);
  }

  function buildCommands() {
    const onLbl = () => nt('cmd_on', 'WŁ');
    const offLbl = () => nt('cmd_off', 'WYŁ');
    const rows = [
      makeCommand(nt('cmd_new_session', 'Nowa sesja'), nt('cmd_grp_actions', 'Akcje'), () => click('newSessionBtn'), null, 'nowy czat rozmowa new chat'),
      makeCommand(nt('cmd_view_chat', 'Przełącz widok: Czat'), nt('cmd_grp_views', 'Widoki'), () => click('chatViewBtn'), null, 'operacje chat ops'),
      makeCommand(nt('cmd_view_automations', 'Przełącz widok: Automatyzacje'), nt('cmd_grp_views', 'Widoki'), () => click('nemoAutomationsNavBtn'), null, 'harmonogramy przepływy automations workflows'),
      makeCommand(nt('cmd_view_analytics', 'Przełącz widok: Analityka'), nt('cmd_grp_views', 'Widoki'), () => { window.setMainView?.('analytics'); if ($('analytics-view')) $('analytics-view').hidden = false; }, null, 'metryki wydajność analytics performance'),
      makeCommand(nt('cmd_view_learning', 'Przełącz widok: Wnioski i zasady'), nt('cmd_grp_views', 'Widoki'), () => { window.setMainView?.('analytics'); if ($('analytics-view')) $('analytics-view').hidden = false; document.querySelector('[data-analytics-pane="learning"]')?.click(); }, null, 'wnioski uczenie reguły learning rules'),
      makeCommand(nt('cmd_preview_toggle', 'Podgląd: Pokaż / Ukryj'), nt('cmd_grp_preview', 'Podgląd'), () => click('browserPreviewBtn'), () => document.querySelector('.main')?.classList.contains('preview-open') ? onLbl() : offLbl(), 'split screen preview'),
      makeCommand(nt('cmd_preview_browser', 'Podgląd: Przeglądarka'), nt('cmd_grp_preview', 'Podgląd'), () => { if (!document.querySelector('.main')?.classList.contains('preview-open')) click('browserPreviewBtn'); document.querySelector('[data-preview-tab="browser"]')?.click(); }),
      makeCommand(nt('cmd_preview_subagents', 'Podgląd: Subagenci'), nt('cmd_grp_preview', 'Podgląd'), () => { if (!document.querySelector('.main')?.classList.contains('preview-open')) click('browserPreviewBtn'); document.querySelector('[data-preview-tab="subagents"]')?.click(); }),
      makeCommand(nt('cmd_preview_desktop', 'Podgląd: Wirtualny pulpit'), nt('cmd_grp_preview', 'Podgląd'), () => { if (!document.querySelector('.main')?.classList.contains('preview-open')) click('browserPreviewBtn'); document.querySelector('[data-preview-tab="desktop"]')?.click(); }, null, 'x11 xvfb aplikacje linux desktop'),
      makeCommand(nt('cmd_recipes', 'Przepisy przeglądarkowe'), nt('cmd_grp_browser', 'Przeglądarka'), () => click('browserRecipesBtn'), null, 'recipes cdp bidi', 'recipes'),
      makeCommand(nt('cmd_toggle_plan', 'Przełącz: Plan'), nt('cmd_grp_modes', 'Tryby'), () => toggleCheckbox('planFirstToggle'), () => $('planFirstToggle')?.checked ? onLbl() : offLbl()),
      makeCommand(nt('cmd_toggle_exact', 'Przełącz: Tryb dokładny'), nt('cmd_grp_modes', 'Tryby'), () => toggleCheckbox('exactMode'), () => $('exactMode')?.checked ? onLbl() : offLbl(), 'weryfikacja reasoning exact'),
      makeCommand(nt('cmd_toggle_subagents', 'Przełącz: Subagenci'), nt('cmd_grp_modes', 'Tryby'), async () => {
        if (window.nemoToggleQuickSetting) { await window.nemoToggleQuickSetting('subagents_enabled'); return; }
        const box = $('subagentsEnabled'); if (!box) return;
        box.checked = !box.checked;
        box.dispatchEvent(new Event('change', { bubbles: true }));
        if (typeof window.saveSettings === 'function') await window.saveSettings();
      }, () => $('subagentsEnabled')?.checked ? onLbl() : offLbl(), 'delegacja agenci subagents'),
      makeCommand(nt('cmd_toggle_ask_risky', 'Przełącz: Pytaj przed ryzykownymi akcjami'), nt('cmd_grp_modes', 'Tryby'), async () => {
        if (window.nemoToggleQuickSetting) { await window.nemoToggleQuickSetting('ask_before_risky'); return; }
        toggleCheckbox('askBeforeRisky');
      }, () => $('askBeforeRisky')?.checked ? onLbl() : offLbl(), 'bezpieczeństwo zgoda approval risky'),
      makeCommand(nt('cmd_toggle_clipboard', 'Przełącz: Narzędzie schowka (clipboard)'), nt('cmd_grp_modes', 'Tryby'), async () => {
        if (window.nemoToggleQuickSetting) { await window.nemoToggleQuickSetting('enable_clipboard_tool'); return; }
        toggleCheckbox('enableClipboardTool');
      }, () => $('enableClipboardTool')?.checked ? onLbl() : offLbl(), 'schowek clipboard opt-in'),
      makeCommand(nt('cmd_toggle_lang', 'Przełącz język: PL ↔ EN'), nt('cmd_grp_settings', 'Ustawienia'), async () => {
        const cur = window.nemoGetLang ? window.nemoGetLang() : 'pl';
        const next = cur === 'en' ? 'pl' : 'en';
        if (window.nemoSetQuickLanguage) await window.nemoSetQuickLanguage(next);
        else { const sel = $('uiLang'); if (sel) { sel.value = next; sel.dispatchEvent(new Event('change', { bubbles: true })); } }
      }, () => (window.nemoGetLang ? window.nemoGetLang().toUpperCase() : 'PL'), 'język language polish english pl en'),
      makeCommand(nt('cmd_quick_controls', 'Otwórz: Szybkie ustawienia'), nt('cmd_grp_settings', 'Ustawienia'), () => click('nemoQuickControlsBtn'), null, 'szybkie ustawienia quick controls toggles'),
      makeCommand(nt('cmd_compress_now', 'Skompresuj kontekst teraz'), nt('cmd_grp_context', 'Kontekst'), () => click('nemo-ctx-compress'), null, 'tokeny pamięć kompresja compress', 'compress'),
      makeCommand(nt('cmd_takeover', 'Przejmij / Oddaj kontrolę przeglądarki'), nt('cmd_grp_browser', 'Przeglądarka'), () => {
        const takeover = $('takeoverInlineBtn');
        if (takeover && getComputedStyle(takeover).display !== 'none') takeover.click();
        else if ($('resumeActivityBtn') && getComputedStyle($('resumeActivityBtn')).display !== 'none') $('resumeActivityBtn').click();
      }, () => document.querySelector('#takeoverInlineBtn.taken-over') ? nt('cmd_taken', 'PRZEJĘTA') : 'NEMO', 'sterowanie ręczne takeover', 'takeover'),
      makeCommand(nt('settings_btn', 'Ustawienia'), nt('cmd_grp_settings', 'Ustawienia'), () => window.openSettings?.('model')),
      addSettingsTab('Model AI', 'model'),
      addSettingsTab('Instrukcja', 'instr'),
      addSettingsTab('Pamięć', 'memory'),
      addSettingsTab('Skille', 'skills'),
      addSettingsTab('Dostęp do stron', 'site-filter'),
      addSettingsTab('Subagenci', 'subagents'),
      addSettingsTab('Serwery MCP', 'mcp'),
      addSettingsTab('Aplikacja', 'app'),
      makeCommand(nt('cmd_open_onboarding', 'Uruchom kreator pierwszego startu'), nt('cmd_grp_settings', 'Ustawienia'), () => window.openOnboardingWizard?.(document.activeElement), null, 'kreator onboarding start wizard konfiguracja setup', 'onboarding'),
      makeCommand(nt('cmd_shutdown', 'Zamknij aplikację (serwer Nemo)'), nt('cmd_grp_actions', 'Akcje'), () => {
        if (typeof window.shutdownApp === 'function') window.shutdownApp();
        else click('shutdownSettingsBtn');
      }, null, 'zamknij wyłącz serwer quit shutdown exit power')
    ];

    const model = $('quickModelSelect');
    if (model) Array.from(model.options).filter(o => o.value && !o.disabled).forEach(option => {
      rows.push(makeCommand(nt('cmd_model_prefix', 'Model: ') + option.textContent.trim(), nt('cmd_grp_models', 'Modele'), () => {
        model.value = option.value;
        model.dispatchEvent(new Event('change', { bubbles: true }));
      }, () => model.value === option.value ? nt('cmd_active', 'AKTYWNY') : '', option.value));
    });

    const sessions = $('sessionsList');
    if (sessions) Array.from(sessions.querySelectorAll('.session-item')).forEach(item => {
      const title = item.querySelector('.session-title')?.textContent?.trim() || item.getAttribute('aria-label') || 'Sesja';
      rows.push(makeCommand(nt('cmd_session_prefix', 'Sesja: ') + title, nt('cmd_grp_sessions', 'Sesje'), () => item.click(), () => item.classList.contains('active') ? nt('cmd_active_f', 'AKTYWNA') : '', 'historia rozmowa session'));
    });

    if (!$('browserRecipesBtn')) {
      const index = rows.findIndex(r => r.id === 'recipes');
      if (index >= 0) rows.splice(index, 1);
    }
    if (!$('nemo-ctx-compress')) {
      const index = rows.findIndex(r => r.id === 'compress');
      if (index >= 0) rows.splice(index, 1);
    }
    const takeover = $('takeoverInlineBtn'), resume = $('resumeActivityBtn');
    if ((!takeover || getComputedStyle(takeover).display === 'none') && (!resume || getComputedStyle(resume).display === 'none')) {
      const index = rows.findIndex(r => r.id === 'takeover');
      if (index >= 0) rows.splice(index, 1);
    }
    return rows;
  }

  const isApplePlatform = () => /Mac|iPhone|iPad|iPod/i.test((navigator.platform || navigator.userAgent || ''));
  const shortcutLabel = () => (isApplePlatform() ? '⌘K' : 'Ctrl+K');
  const shortcutTitle = () => (isApplePlatform() ? nt('cmd_trigger_title_mac', 'Paleta poleceń (⌘K)') : nt('cmd_trigger_title', 'Paleta poleceń (Ctrl+K)'));

  function applyPaletteLang() {
    const trig = $('nemoCommandPaletteTrigger');
    if (trig) {
      trig.setAttribute('aria-label', nt('cmd_trigger_aria', 'Paleta poleceń'));
      trig.title = shortcutTitle();
      const kbd = trig.querySelector('span');
      if (kbd) kbd.textContent = shortcutLabel();
    }
    if (dialogEl) dialogEl.setAttribute('aria-label', nt('cmd_trigger_aria', 'Paleta poleceń'));
    if (dialogTitle) dialogTitle.textContent = nt('cmd_trigger_aria', 'Paleta poleceń');
    if (closeBtn) closeBtn.setAttribute('aria-label', nt('cmd_close_aria', 'Zamknij paletę'));
    if (input) {
      input.placeholder = nt('cmd_placeholder', 'Szukaj polecenia, widoku, sesji lub modelu…');
      input.setAttribute('aria-label', nt('cmd_search_aria', 'Szukaj polecenia'));
    }
    if (status) status.textContent = nt('cmd_footer', '↑ ↓ nawigacja  ·  Enter wybierz  ·  Esc zamknij');
    if (overlay && !overlay.hidden) { commands = buildCommands(); render(); }
  }

  function ensureUi() {
    const system = document.querySelector('.nemo-system-pill');
    if (system && !$('nemoCommandPaletteTrigger')) {
      const button = document.createElement('button');
      button.id = 'nemoCommandPaletteTrigger'; button.type = 'button'; button.className = 'nemo-command-trigger';
      button.setAttribute('aria-label', nt('cmd_trigger_aria', 'Paleta poleceń')); button.title = shortcutTitle();
      button.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.8" cy="10.8" r="6.8"></circle><path d="m16 16 5 5"></path></svg><span>' + shortcutLabel() + '</span>';
      const settings = $('nemoSettingsMount');
      if (settings?.parentElement === system) system.insertBefore(button, settings); else system.appendChild(button);
      button.addEventListener('click', open);
    }
    if (overlay) return;
    overlay = document.createElement('div'); overlay.id = 'nemoCommandPalette'; overlay.className = 'nemo-command-overlay';
    overlay.hidden = true; overlay.setAttribute('aria-hidden', 'true');
    dialogEl = document.createElement('section'); dialogEl.className = 'nemo-command-dialog'; dialogEl.setAttribute('role', 'dialog');
    dialogEl.setAttribute('aria-modal', 'true'); dialogEl.setAttribute('aria-label', nt('cmd_trigger_aria', 'Paleta poleceń'));
    const head = document.createElement('header'); head.className = 'nemo-command-head';
    dialogTitle = document.createElement('strong'); dialogTitle.textContent = nt('cmd_trigger_aria', 'Paleta poleceń');
    closeBtn = document.createElement('button'); closeBtn.type = 'button'; closeBtn.className = 'nemo-command-close';
    closeBtn.setAttribute('aria-label', nt('cmd_close_aria', 'Zamknij paletę')); closeBtn.textContent = '×'; closeBtn.addEventListener('click', closePalette);
    head.append(dialogTitle, closeBtn);
    input = document.createElement('input'); input.id = 'nemoCommandPaletteInput'; input.type = 'search';
    input.autocomplete = 'off'; input.spellcheck = false; input.placeholder = nt('cmd_placeholder', 'Szukaj polecenia, widoku, sesji lub modelu…');
    input.setAttribute('aria-label', nt('cmd_search_aria', 'Szukaj polecenia')); input.setAttribute('aria-controls', 'nemoCommandPaletteList');
    list = document.createElement('div'); list.id = 'nemoCommandPaletteList'; list.className = 'nemo-command-list';
    list.setAttribute('role', 'listbox'); status = document.createElement('footer'); status.className = 'nemo-command-footer';
    status.textContent = nt('cmd_footer', '↑ ↓ nawigacja  ·  Enter wybierz  ·  Esc zamknij');
    dialogEl.append(head, input, list, status); overlay.appendChild(dialogEl); document.body.appendChild(overlay);
    input.addEventListener('input', render);
    input.addEventListener('keydown', onPaletteKeydown);
    overlay.addEventListener('mousedown', e => { if (e.target === overlay) closePalette(); });
  }

  function filteredCommands() {
    const q = normalize(input.value.trim());
    return commands.filter(c => !q || normalize(c.label + ' ' + c.group + ' ' + c.keywords).includes(q));
  }
  function render() {
    const filtered = filteredCommands(); list.replaceChildren();
    if (!filtered.length) { const empty = document.createElement('div'); empty.className = 'nemo-command-empty'; empty.textContent = nt('cmd_empty', 'Brak pasujących poleceń'); list.appendChild(empty); activeIndex = 0; return; }
    activeIndex = Math.max(0, Math.min(activeIndex, filtered.length - 1));
    filtered.forEach((command, index) => {
      const row = document.createElement('button'); row.type = 'button'; row.className = 'nemo-command-row';
      row.setAttribute('role', 'option'); row.setAttribute('aria-selected', String(index === activeIndex));
      const main = document.createElement('span'); main.className = 'nemo-command-main';
      const label = document.createElement('strong'); label.textContent = command.label;
      const group = document.createElement('small'); group.textContent = command.group;
      main.append(label, group);
      const state = document.createElement('span'); state.className = 'nemo-command-state'; state.textContent = command.state?.() || '';
      row.append(main, state); row.addEventListener('mouseenter', () => { activeIndex = index; syncActive(); });
      row.addEventListener('click', () => execute(command)); list.appendChild(row);
    });
    syncActive();
  }
  function syncActive() {
    const rows = list.querySelectorAll('.nemo-command-row');
    rows.forEach((row, i) => row.setAttribute('aria-selected', String(i === activeIndex)));
    rows[activeIndex]?.scrollIntoView({ block: 'nearest' });
  }
  async function execute(command) {
    closePalette();
    try { await command.run(); }
    catch (error) { console.error('[Nemo command palette]', error); }
  }
  function onPaletteKeydown(event) {
    const rows = filteredCommands();
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault(); activeIndex = (activeIndex + (event.key === 'ArrowDown' ? 1 : -1) + rows.length) % Math.max(rows.length, 1); syncActive();
    } else if (event.key === 'Enter') {
      event.preventDefault(); if (rows[activeIndex]) execute(rows[activeIndex]);
    } else if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closePalette(); }
  }
  function open() {
    ensureUi(); if (!overlay) return;
    if (!overlay.hidden) { closePalette(); return; }
    window.nemoCloseEnvironment?.();window.nemoCloseQuickControls?.(false);window.nemoCloseAttachmentMenu?.();
    const sessions=$('nemoSessionDropdown');if(sessions&&!sessions.hidden){sessions.hidden=true;$('nemoSessionBackdrop')&&($('nemoSessionBackdrop').hidden=true);$('nemoSpatialShell')?.classList.remove('nemo-sessions-open');$('nemoSessionTrigger')?.setAttribute('aria-expanded','false');}
    const context=$('nemo-ctx-details');if(context)context.hidden=true;$('nemo-ctx-summary')?.setAttribute('aria-expanded','false');
    previousFocus = document.activeElement;
    commands = buildCommands(); activeIndex = 0; input.value = '';
    overlay.hidden = false; overlay.setAttribute('aria-hidden', 'false'); document.body.classList.add('nemo-command-open');
    render(); input.focus({ preventScroll: true });
  }
  function closePalette() {
    if (!overlay || overlay.hidden) return;
    overlay.hidden = true; overlay.setAttribute('aria-hidden', 'true'); document.body.classList.remove('nemo-command-open');
    const visible = (node) => !!(node && node.isConnected && node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden' && !node.closest('[hidden]'));
    const target = visible(previousFocus) ? previousFocus : (visible($('input')) ? $('input') : $('nemoCommandPaletteTrigger'));
    previousFocus = null; target?.focus?.({ preventScroll: true });
  }
  function globalKeys(event) {
    const key = String(event.key || '').toLowerCase();
    if ((event.ctrlKey || event.metaKey) && key === 'k') {
      event.preventDefault(); event.stopPropagation(); event.stopImmediatePropagation(); open(); return;
    }
    if (!overlay || overlay.hidden) return;
    if (key === 'escape') { event.preventDefault(); event.stopPropagation(); event.stopImmediatePropagation(); closePalette(); }
  }
  function init() {
    ensureUi();
    window.addEventListener('keydown', globalKeys, true);
    window.addEventListener('nemo-language-change', applyPaletteLang);
    const observer = new MutationObserver(() => { if (overlay && !overlay.hidden) { commands = buildCommands(); render(); } });
    const sessions = $('sessionsList'); if (sessions) observer.observe(sessions, { childList: true, subtree: true, characterData: true });
    const models = $('quickModelSelect'); if (models) observer.observe(models, { childList: true, subtree: true });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true }); else init();
  window.NemoCommandPalette = { open, close: closePalette };
})();
