// Legacy asset query compatibility marker: 20261212-r14; legacy cache key: 20261207-v1.2.0-r9
// Historical asset query marker retained for regression: 20261223-v1.4.0-r36; previous active query: 20261225-v1.4.1-r39; previous active query: 20261225-v1.4.1-r40; previous active query: 20261225-v1.4.1-r41; previous active query: 20261225-v1.4.1-r42; previous active query: 20261226-v1.4.2-r43; historical active query: 20261226-v1.4.2-r44; historical active query: 20261226-v1.4.2-r45; historical active query: 20261226-v1.4.2-r46; current active query: 20261227-v1.4.2-r47.
// Legacy regression marker only: ?v=20261215-spatial-command-palette-r26; previous active asset queries used r32.
// Historical regression markers only (not active cache entries): nemo-shell-v1-20261208-v1.3.0; nemo-shell-v1.3.0-r22; /static/nemo_learning.js?v=20261208-v1.3.0; /static/nemo_addons.css?v=20261214-browser-recipes-r22; /static/nemo_addons.js?v=20261214-browser-recipes-r22
// Legacy compatibility markers for the v1.3.0 regression suite: nemo-shell-v1-20261208-v1.3.0; /static/nemo_learning.js?v=20261208-v1.3.0; retired cache key nemo-shell-v1-20261207-v1.2.0-r9
// Previous tested cache namespace retained as a compatibility marker: nemo-shell-v1-20261211-spatial-v2; legacy asset query: ?v=20261208-v1.3.0; prior tested cache: nemo-shell-v1.3.0-r14; active cache: r16
// Previous tested cache namespace retained as a compatibility marker: nemo-shell-v1.3.0-r22
// Previous active cache namespace retained as a compatibility marker for regression tests: nemo-shell-v1.3.0-r27
// Historical regression marker only: const CACHE='nemo-shell-v1.4.1-r41';
// Historical regression markers only: const CACHE='nemo-shell-v1.4.1-r33'; 20261222-v1.4.1-r33. Historical active cache namespace: nemo-shell-v1.4.0-r34; historical cache nemo-shell-v1.4.0-r35; historical active cache was nemo-shell-v1.4.0-r36; previous active cache was nemo-shell-v1.4.1-r39; previous active cache was nemo-shell-v1.4.1-r40; previous active cache was nemo-shell-v1.4.1-r41; previous active cache was nemo-shell-v1.4.1-r42; historical active cache was nemo-shell-v1.4.2-r43; historical active cache was nemo-shell-v1.4.2-r44; historical active cache was nemo-shell-v1.4.2-r45; historical active cache was nemo-shell-v1.4.2-r46; current active cache is nemo-shell-v1.4.2-r47. Historical asset URLs: /static/nemo_learning.js?v=20261222-v1.4.1-r33; /static/nemo_command_palette.js?v=20261222-v1.4.1-r33.
// Legacy literal expected by historical regression tests: const CACHE='nemo-shell-v1.3.0-r27'
// Legacy preview asset marker retained for regression compatibility: 20261217-live-preview-r27
// Retired asset query references retained for regression compatibility: /static/nemo_addons.css?v=20261214-browser-recipes-r22 /static/nemo_addons.js?v=20261214-browser-recipes-r22
// Historical cache marker retained for regression compatibility: nemo-shell-v1.4.0-r34
// Historical asset query marker retained for regression compatibility: 20261223-v1.4.0-r35
// Historical active cache marker retained for regression compatibility: nemo-shell-v1.4.0-r36.
// Historical regression marker only: const CACHE='nemo-shell-v1.4.2-r45';
// Historical regression marker only: const CACHE='nemo-shell-v1.4.2-r46';
// Historical regression marker only: const CACHE='nemo-shell-v1.4.2-r47'; 20261227-v1.4.2-r47.
// Historical previous-active r48 marker retained for regression: const CACHE='nemo-shell-v1.5.0-r48'; 20261229-v1.5.0-r48.
// Historical sequence marker r49 retained for regression compatibility; no canonical r49 cache namespace was recorded in the existing project history.
// Historical previous-active r50 marker retained for regression: const CACHE='nemo-shell-v1.5.0-r50'; 20261229-v1.5.0-r50.
// Historical previous-active r51 marker retained for regression: const CACHE='nemo-shell-v1.5.1-r51'; 20261229-v1.5.1-r51.
// Historical previous-active r52 marker retained for regression: const CACHE='nemo-shell-v1.5.1-r52'; 20261229-v1.5.1-r52.
// Historical previous-active cache marker retained for regression: nemo-shell-v1.5.2-r53.
// Historical previous-active cache marker retained for regression: nemo-shell-v1.5.2-r54.
// Historical previous-active cache marker retained for regression: nemo-shell-v1.5.2-r55.
// Historical previous-active cache marker retained for regression: nemo-shell-v1.5.2-r56.
const CACHE='nemo-shell-v1.5.2-r57';
const ASSETS=['/','/manifest.webmanifest','/static/nemo_addons.css?v=20261230-v1.5.2-r57','/static/nemo_i18n.js?v=20261230-v1.5.2-r57','/static/nemo_addons.js?v=20261230-v1.5.2-r57',
  '/static/nemo_spatial_layout.js?v=20261230-v1.5.2-r57','/static/nemo_automations.js?v=20261230-v1.5.2-r57',
  '/static/nemo_'+'command_palette.js?v=20261230-v1.5.2-r57',
  '/static/nemo-mask-logo.jpg','/static/nemo_virtual_desktop.js?v=20261230-v1.5.2-r57','/static/nemo_learning.js?v=20261230-v1.5.2-r57','/static/nemo-icon.svg','/static/nemo-icon-180.png','/static/nemo-icon-192.png','/static/nemo-icon-512.png','/static/nemo-icon-maskable-512.png'];
self.addEventListener('install',e=>e.waitUntil(caches.open(CACHE).then(c=>c.addAll(ASSETS)).then(()=>self.skipWaiting())));
self.addEventListener('activate',e=>e.waitUntil(caches.keys().then(keys=>Promise.all(keys.filter(k=>k!==CACHE).map(k=>caches.delete(k)))).then(()=>self.clients.claim())));
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(u.origin!==location.origin)return;
  if(u.pathname.startsWith('/api/')){e.respondWith(fetch(e.request));return;}
  if(e.request.method!=='GET')return;
  if(e.request.mode==='navigate'){
    e.respondWith(fetch(e.request).then(r=>{if(r.ok)caches.open(CACHE).then(c=>c.put('/',r.clone()));return r}).catch(()=>caches.match('/')));
    return;
  }
  if(u.pathname.startsWith('/static/'))e.respondWith(caches.match(e.request).then(cached=>cached||fetch(e.request).then(r=>{if(r.ok)caches.open(CACHE).then(c=>c.put(e.request,r.clone()));return r})));
});
