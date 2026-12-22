/* Nemo Command Palette — local UI actions only; no API or backend changes. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const normalize = (value) => String(value || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLocaleLowerCase('pl-PL');
  let overlay, input, list, status, activeIndex = 0, commands = [], previousFocus = null;

  function makeCommand(label, group, run, state, keywords) {
    return { label, group, run, state: state || (() => ''), keywords: keywords || '' };
  }
  function click(id) { const el = $(id); if (!el) return false; el.click(); return true; }
  function toggleCheckbox(id) { const el = $(id); if (!el || el.disabled) return false; el.click(); return true; }
  function addSettingsTab(label, tab) {
    return makeCommand('Ustawienia: ' + label, 'Ustawienia', () => window.openSettings?.(tab), null, 'ustawienia konfiguracja');
  }

  function buildCommands() {
    const rows = [
      makeCommand('Nowa sesja', 'Akcje', () => click('newSessionBtn'), null, 'nowy czat rozmowa'),
      makeCommand('Przełącz widok: Czat', 'Widoki', () => click('chatViewBtn'), null, 'operacje'),
      makeCommand('Przełącz widok: Automatyzacje', 'Widoki', () => click('nemoAutomationsNavBtn'), null, 'harmonogramy przepływy'),
      makeCommand('Przełącz widok: Analityka', 'Widoki', () => { window.setMainView?.('analytics'); if ($('analytics-view')) $('analytics-view').hidden = false; }, null, 'metryki wydajność'),
      makeCommand('Przełącz widok: Wnioski i zasady', 'Widoki', () => { window.setMainView?.('analytics'); if ($('analytics-view')) $('analytics-view').hidden = false; document.querySelector('[data-analytics-pane="learning"]')?.click(); }, null, 'wnioski uczenie reguły'),
      makeCommand('Podgląd: Pokaż / Ukryj', 'Podgląd', () => click('browserPreviewBtn'), () => document.querySelector('.main')?.classList.contains('preview-open') ? 'WŁ' : 'WYŁ', 'split screen'),
      makeCommand('Podgląd: Przeglądarka', 'Podgląd', () => { if (!document.querySelector('.main')?.classList.contains('preview-open')) click('browserPreviewBtn'); document.querySelector('[data-preview-tab="browser"]')?.click(); }),
      makeCommand('Podgląd: Subagenci', 'Podgląd', () => { if (!document.querySelector('.main')?.classList.contains('preview-open')) click('browserPreviewBtn'); document.querySelector('[data-preview-tab="subagents"]')?.click(); }),
      makeCommand('Podgląd: Wirtualny pulpit', 'Podgląd', () => { if (!document.querySelector('.main')?.classList.contains('preview-open')) click('browserPreviewBtn'); document.querySelector('[data-preview-tab="desktop"]')?.click(); }, null, 'x11 xvfb aplikacje linux'),
      makeCommand('Przepisy przeglądarkowe', 'Przeglądarka', () => click('browserRecipesBtn'), null, 'recipes cdp bidi'),
      makeCommand('Przełącz: Plan', 'Tryby', () => toggleCheckbox('planFirstToggle'), () => $('planFirstToggle')?.checked ? 'WŁ' : 'WYŁ'),
      makeCommand('Przełącz: Tryb dokładny', 'Tryby', () => toggleCheckbox('exactMode'), () => $('exactMode')?.checked ? 'WŁ' : 'WYŁ', 'weryfikacja reasoning'),
      makeCommand('Przełącz: Subagenci', 'Tryby', async () => {
        const box = $('subagentsEnabled'); if (!box) return;
        if (typeof window.openSettings === 'function') window.openSettings('subagents');
        box.checked = !box.checked;
        box.dispatchEvent(new Event('change', { bubbles: true }));
        if (typeof window.saveSettings === 'function') await window.saveSettings();
      }, () => $('subagentsEnabled')?.checked ? 'WŁ' : 'WYŁ', 'delegacja agenci'),
      makeCommand('Skompresuj kontekst teraz', 'Kontekst', () => click('nemo-ctx-compress'), null, 'tokeny pamięć kompresja'),
      makeCommand('Przejmij / Oddaj kontrolę przeglądarki', 'Przeglądarka', () => {
        const takeover = $('takeoverInlineBtn');
        if (takeover && getComputedStyle(takeover).display !== 'none') takeover.click();
        else if ($('resumeActivityBtn') && getComputedStyle($('resumeActivityBtn')).display !== 'none') $('resumeActivityBtn').click();
      }, () => document.querySelector('#takeoverInlineBtn.taken-over') ? 'PRZEJĘTA' : 'NEMO', 'sterowanie ręczne'),
      makeCommand('Ustawienia', 'Ustawienia', () => window.openSettings?.('model')),
      addSettingsTab('Model AI', 'model'),
      addSettingsTab('Instrukcja i Presety', 'instr'),
      addSettingsTab('Skille', 'skills'),
      addSettingsTab('Serwery MCP', 'mcp'),
      addSettingsTab('Pamięć', 'memory'),
      addSettingsTab('Subagenci', 'subagents'),
      addSettingsTab('Aplikacja', 'app')
    ];

    const model = $('quickModelSelect');
    if (model) Array.from(model.options).filter(o => o.value && !o.disabled).forEach(option => {
      rows.push(makeCommand('Model: ' + option.textContent.trim(), 'Modele', () => {
        model.value = option.value;
        model.dispatchEvent(new Event('change', { bubbles: true }));
      }, () => model.value === option.value ? 'AKTYWNY' : '', option.value));
    });

    const sessions = $('sessionsList');
    if (sessions) Array.from(sessions.querySelectorAll('.session-item')).forEach(item => {
      const title = item.querySelector('.session-title')?.textContent?.trim() || item.getAttribute('aria-label') || 'Sesja';
      rows.push(makeCommand('Sesja: ' + title, 'Sesje', () => item.click(), () => item.classList.contains('active') ? 'AKTYWNA' : '', 'historia rozmowa'));
    });

    if (!$('browserRecipesBtn')) {
      const index = rows.findIndex(r => r.label === 'Przepisy przeglądarkowe');
      if (index >= 0) rows.splice(index, 1);
    }
    if (!$('nemo-ctx-compress')) {
      const index = rows.findIndex(r => r.label === 'Skompresuj kontekst teraz');
      if (index >= 0) rows.splice(index, 1);
    }
    const takeover = $('takeoverInlineBtn'), resume = $('resumeActivityBtn');
    if ((!takeover || getComputedStyle(takeover).display === 'none') && (!resume || getComputedStyle(resume).display === 'none')) {
      const index = rows.findIndex(r => r.label.startsWith('Przejmij / Oddaj'));
      if (index >= 0) rows.splice(index, 1);
    }
    return rows;
  }

  function ensureUi() {
    const system = document.querySelector('.nemo-system-pill');
    if (system && !$('nemoCommandPaletteTrigger')) {
      const button = document.createElement('button');
      button.id = 'nemoCommandPaletteTrigger'; button.type = 'button'; button.className = 'nemo-command-trigger';
      button.setAttribute('aria-label', 'Paleta poleceń'); button.title = 'Paleta poleceń (Ctrl+K)';
      button.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.8" cy="10.8" r="6.8"></circle><path d="m16 16 5 5"></path></svg><span>⌘K</span>';
      const settings = $('nemoSettingsMount');
      if (settings?.parentElement === system) system.insertBefore(button, settings); else system.appendChild(button);
      button.addEventListener('click', open);
    }
    if (overlay) return;
    overlay = document.createElement('div'); overlay.id = 'nemoCommandPalette'; overlay.className = 'nemo-command-overlay';
    overlay.hidden = true; overlay.setAttribute('aria-hidden', 'true');
    const dialog = document.createElement('section'); dialog.className = 'nemo-command-dialog'; dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true'); dialog.setAttribute('aria-label', 'Paleta poleceń');
    const head = document.createElement('header'); head.className = 'nemo-command-head';
    const title = document.createElement('strong'); title.textContent = 'Paleta poleceń';
    const close = document.createElement('button'); close.type = 'button'; close.className = 'nemo-command-close';
    close.setAttribute('aria-label', 'Zamknij paletę'); close.textContent = '×'; close.addEventListener('click', closePalette);
    head.append(title, close);
    input = document.createElement('input'); input.id = 'nemoCommandPaletteInput'; input.type = 'search';
    input.autocomplete = 'off'; input.spellcheck = false; input.placeholder = 'Szukaj polecenia, widoku, sesji lub modelu…';
    input.setAttribute('aria-label', 'Szukaj polecenia'); input.setAttribute('aria-controls', 'nemoCommandPaletteList');
    list = document.createElement('div'); list.id = 'nemoCommandPaletteList'; list.className = 'nemo-command-list';
    list.setAttribute('role', 'listbox'); status = document.createElement('footer'); status.className = 'nemo-command-footer';
    status.textContent = '↑ ↓ nawigacja  ·  Enter wybierz  ·  Esc zamknij';
    dialog.append(head, input, list, status); overlay.appendChild(dialog); document.body.appendChild(overlay);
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
    if (!filtered.length) { const empty = document.createElement('div'); empty.className = 'nemo-command-empty'; empty.textContent = 'Brak pasujących poleceń'; list.appendChild(empty); activeIndex = 0; return; }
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
    const observer = new MutationObserver(() => { if (overlay && !overlay.hidden) { commands = buildCommands(); render(); } });
    const sessions = $('sessionsList'); if (sessions) observer.observe(sessions, { childList: true, subtree: true, characterData: true });
    const models = $('quickModelSelect'); if (models) observer.observe(models, { childList: true, subtree: true });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true }); else init();
  window.NemoCommandPalette = { open, close: closePalette };
})();
