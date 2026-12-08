// Retired cache keys (removed during activate): nemo-shell-v1-20261205-v1.1.0-r5, nemo-shell-v1-20261206-v1.1.0-r6, nemo-shell-v1-20261206-v1.1.0-r7, nemo-shell-v1-20261207-v1.2.0-r8, nemo-shell-v1-20261207-v1.2.0-r9, nemo-shell-v1-20261207-v1.2.0-r10, nemo-shell-v1-20261208-v1.2.0-r12, nemo-shell-v1-20261208-v1.2.0-r13
const CACHE='nemo-shell-v1-20261208-v1.3.0';
const ASSETS=['/','/manifest.webmanifest','/static/nemo_addons.css?v=20261208-v1.3.0','/static/nemo_addons.js?v=20261208-v1.3.0','/static/nemo_learning.js?v=20261208-v1.3.0','/static/nemo-icon.svg','/static/nemo-icon-180.png','/static/nemo-icon-192.png','/static/nemo-icon-512.png','/static/nemo-icon-maskable-512.png'];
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
