/* Heliograph's service worker: notifications, and opening without a connection.
   Everything is asked for from the server first; what's kept is only used when that fails (or takes very long). Kept:
   the page, its fonts and icons, and the last answer to the read-only requests below, on this device only. Seeing
   the sign-in page, or a request refused as signed out, throws all of it away. */
const KEPT='heliograph-1',MOST=150,SLOW=8000;
/* Heliograph answers these by itself, so no answer in SLOW ms means a bad connection. The others may wait for Hardcover. */
const QUICK=/^\/$|^\/api\/(me|status|books)$/;
const DATA=/^\/api\/(me|status|books|goal|series|stats|book\/\d+|book\/\d+\/cover)$/;
const LOOKS=/^\/(fonts|logos|icons)\/|^\/(apple-touch-icon|icon-512)\.png$/;

self.addEventListener('install',e=>{self.skipWaiting();e.waitUntil(page(new Request('/')).catch(()=>{}))});
self.addEventListener('activate',e=>e.waitUntil((async()=>{
  for(const k of await caches.keys())if(k!==KEPT)await caches.delete(k);
  await self.clients.claim()})()));

async function keep(key,r){
  const body=await r.clone().blob(),head=new Headers(r.headers);head.set('X-Kept-At',String(Date.now()));
  const c=await caches.open(KEPT);await c.delete(key);await c.put(key,new Response(body,{status:r.status,headers:head}));
  const keys=await c.keys();                                           // oldest first; the page itself always stays
  for(const k of keys.slice(0,Math.max(0,keys.length-MOST)))if(new URL(k.url).pathname!=='/')await c.delete(k)}

async function kept(key){
  const r=await (await caches.open(KEPT)).match(key);if(!r)return null;
  const head=new Headers(r.headers);head.set('X-Offline',head.get('X-Kept-At')||'1');
  return new Response(await r.blob(),{status:r.status,headers:head})}

/* A proxy or tunnel saying Heliograph isn't there (Heliograph's own errors are JSON). */
const away=r=>r.status>=502&&!(r.headers.get('Content-Type')||'').startsWith('application/json');

async function ask(req,key,store){
  let timer;const slow=new Promise(ok=>{if(QUICK.test(new URL(req.url).pathname))timer=setTimeout(()=>ok(null),SLOW)});
  const net=fetch(req).then(async r=>{await store(r).catch(()=>{});return r});
  net.catch(()=>{});
  try{const first=await Promise.race([net,slow]);
    if(first&&!away(first))return first;
    return await kept(key)||first||await net}                          // slow, but nothing kept: wait for it after all
  catch(x){const old=await kept(key);if(old)return old;throw x}
  finally{clearTimeout(timer)}}

const page=req=>ask(req,'/',async r=>{const what=r.headers.get('X-Heliograph-Page');
  if(what==='app'&&r.ok)await keep('/',r);else if(what==='sign-in')await caches.delete(KEPT)});
const data=req=>ask(req,req.url,async r=>{
  if(r.status===401)await caches.delete(KEPT);else if(r.ok)await keep(req.url,r)});
const NOWHERE='<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
  +'<title>Heliograph</title><body style="font:16px system-ui;background:#0c0f16;color:#f4f6ff;padding:15vh 24px;text-align:center">'
  +'<h1 style="font-size:22px">Can’t reach Heliograph</h1><p>You’re offline, or the server is down.</p><p><a href="/" style="color:#4d9fff">Try again</a></p>';

self.addEventListener('fetch',e=>{const req=e.request,u=new URL(req.url);
  if(req.method!=='GET'||u.origin!==location.origin)return;
  if(req.mode==='navigate'){if(u.pathname==='/')e.respondWith(page(req).catch(()=>new Response(NOWHERE,{status:503,headers:{'Content-Type':'text/html; charset=utf-8'}})))}
  else if(DATA.test(u.pathname)||LOOKS.test(u.pathname))e.respondWith(data(req))});

// ---- notifications (sent by push.py)
self.addEventListener('push',e=>{let d={};try{d=e.data.json()}catch(x){}
  const jobs=[self.registration.showNotification(d.title||'Heliograph',{body:d.body||'',tag:d.tag||undefined,renotify:!!d.tag,
    icon:'/icon-512.png',data:{url:d.url||'/'}})];
  if(typeof d.badge==='number'&&navigator.setAppBadge)jobs.push((d.badge?navigator.setAppBadge(d.badge):navigator.clearAppBadge()).catch(()=>{}));
  e.waitUntil(Promise.all(jobs))});
self.addEventListener('notificationclick',e=>{e.notification.close();
  const u=new URL((e.notification.data||{}).url||'/',location.origin);if(u.origin!==location.origin)return;
  e.waitUntil((async()=>{const open=(await self.clients.matchAll({type:'window',includeUncontrolled:true}))[0];
    if(!open)return self.clients.openWindow(u.href);
    await open.focus();open.postMessage({open:u.search})})())});
