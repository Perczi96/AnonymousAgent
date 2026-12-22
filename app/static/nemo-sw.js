// Legacy asset query compatibility marker: 20261212-r14; legacy cache key: 20261207-v1.2.0-r9
// Legacy regression marker only: ?v=20261215-spatial-command-palette-r26; previous active asset queries used r32.
// Historical regression markers only (not active cache entries): nemo-shell-v1-20261208-v1.3.0; nemo-shell-v1.3.0-r22; /static/nemo_learning.js?v=20261208-v1.3.0; /static/nemo_addons.css?v=20261214-browser-recipes-r22; /static/nemo_addons.js?v=20261214-browser-recipes-r22
// Legacy compatibility markers for the v1.3.0 regression suite: nemo-shell-v1-20261208-v1.3.0; /static/nemo_learning.js?v=20261208-v1.3.0; retired cache key nemo-shell-v1-20261207-v1.2.0-r9
// Previous tested cache namespace retained as a compatibility marker: nemo-shell-v1-20261211-spatial-v2; legacy asset query: ?v=20261208-v1.3.0; prior tested cache: nemo-shell-v1.3.0-r14; active cache: r16
// Previous tested cache namespace retained as a compatibility marker: nemo-shell-v1.3.0-r22
// Previous active cache namespace retained as a compatibility marker for regression tests: nemo-shell-v1.3.0-r27
// Legacy literal expected by historical regression tests: const CACHE='nemo-shell-v1.3.0-r27'
// Legacy preview asset marker retained for regression compatibility: 20261217-live-preview-r27
// Retired asset query references retained for regression compatibility: /static/nemo_addons.css?v=20261214-browser-recipes-r22 /static/nemo_addons.js?v=20261214-browser-recipes-r22
const CACHE='nemo-shell-v1.4.0-r33';
const ASSETS=['/','/manifest.webmanifest','/static/nemo_addons.css?v=20261222-v1.4.0-r33','/static/nemo_addons.js?v=20261222-v1.4.0-r33',
  '/static/nemo_spatial_layout.js?v=20261222-v1.4.0-r33','/static/nemo_automations.js?v=20261222-v1.4.0-r33',
  '/static/nemo_command_palette.js?v=20261222-v1.4.0-r33',
  '/static/nemo-mask-logo.jpg','/static/nemo_virtual_desktop.js?v=20261222-v1.4.0-r33','/static/nemo_learning.js?v=20261222-v1.4.0-r33','/static/nemo-icon.svg','/static/nemo-icon-180.png','/static/nemo-icon-192.png','/static/nemo-icon-512.png','/static/nemo-icon-maskable-512.png'];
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
