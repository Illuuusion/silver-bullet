// One browser entrypoint. Only the product's existing Next.js proxies reach API.
const http = require('node:http');
const https = require('node:https');

function productRoute(method, pathname, teamImports = false) {
  if (!['GET', 'HEAD', 'POST'].includes(method)) return false;
  if (method !== 'POST' && (
    ['/', '/connect/instagram/callback', '/legal', '/legal/terms', '/legal/privacy', '/favicon.ico', '/silver-bullet-sb-sidebar-transparent.png'].includes(pathname)
    || /^\/(?:_next\/static|brand)\/[a-zA-Z0-9_.\/-]+$/.test(pathname)
  )) return true;
  if (method === 'HEAD') return false;
  const uuid = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}';
  if (teamImports && method === 'POST' && (
    ['/api/instagram/start', '/api/instagram/complete', '/api/workspace/studio/analyze'].includes(pathname)
    || new RegExp(`^/api/instagram/${uuid}/(?:import|import-pause|disconnect)$`).test(pathname)
  )) return true;
  // Backend sessions and ownership guard the allowed product surface.
  if (method === 'GET' && (
    ['/api/workspace/status', '/api/workspace/accounts', '/api/workspace/insights', '/api/workspace/drafts', '/api/workspace/studio/capabilities', '/api/workspace/studio/history', '/api/workspace/studio/reels'].includes(pathname)
    || new RegExp(`^/api/workspace/(?:accounts/${uuid}/avatar|content/${uuid}/thumbnail|studio/notes/${uuid}|drafts/${uuid}(?:/(?:references|publications))?)$`).test(pathname)
    || new RegExp(`^/api/instagram/(?:status|${uuid}/(?:imported-content|import-status))$`).test(pathname)
  )) return true;
  if (method === 'POST' && (
    pathname === '/api/workspace/studio/notes'
    || new RegExp(`^/api/workspace/(?:accounts/${uuid}/select|studio/(?:notes/${uuid}/(?:save|generate|delete|restore)|jobs/${uuid}/cancel)|drafts/${uuid}/save)$`).test(pathname)
  )) return true;
  const auth = pathname.replace(/^\/api\/auth\//, '');
  return method === 'GET'
    ? ['session', 'onboarding', 'pilot-availability', 'instagram/availability', 'legal/documents', 'legal/status', 'legal/pending'].includes(auth)
      || /^legal\/documents\/[a-z][a-z0-9-]{0,63}\/[a-zA-Z0-9._-]{1,64}\/(ru|en)$/.test(auth)
    : ['instagram/start', 'instagram/complete', 'logout', 'logout-all', 'onboarding', 'legal/accept', 'legal/consent', 'legal/pending/accept', 'legal/pending/cancel'].includes(auth);
}

function createGateway({origin, upstream, tls, teamImports = false}) {
  const publicURL = new URL(origin), target = new URL(upstream);
  if (publicURL.protocol !== 'https:' || publicURL.origin !== origin || publicURL.username || publicURL.password
      || target.protocol !== 'http:' || target.hostname !== '127.0.0.1' || target.pathname !== '/' || target.search || target.hash || target.username || target.password) throw Error('Exact HTTPS origin and loopback web upstream required');
  let windowStarted = Date.now(), requests = 0, authRequests = 0;
  const handler = async (request, response) => {
    function fail(status) { response.writeHead(status, {'Content-Type':'application/json','Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'}); response.end(JSON.stringify({detail:'Request unavailable'})); }
    if (!request.url?.startsWith('/') || request.url.startsWith('//') || request.url.includes('\\')) return fail(404);
    let pathname;
    try { pathname = new URL(request.url, origin).pathname; } catch { return fail(400); }
    if (request.headersDistinct.host?.length !== 1 || request.headers.host !== publicURL.host
        || !productRoute(request.method, pathname, teamImports)) return fail(404);
    if (request.headersDistinct.origin?.length > 1
        || (request.headers.origin && request.headers.origin !== origin)
        || (request.method === 'POST' && request.headers.origin !== origin)) return fail(403);
    if (Date.now() - windowStarted > 60000) { windowStarted = Date.now(); requests = authRequests = 0; }
    if (++requests > 1200 || (pathname === '/api/auth/instagram/start' && ++authRequests > 10)) return fail(429);
    const limit = /\/studio\/|\/(save|prepare)$/.test(pathname) ? 32768 : 4096;
    if (request.headers['content-length'] && (!/^\d+$/.test(request.headers['content-length']) || Number(request.headers['content-length']) > limit)) return fail(413);
    const chunks = [];
    let length = 0;
    try {
      for await (const chunk of request) { length += chunk.length; if (length > limit) return fail(413); chunks.push(chunk); }
    } catch { if (!response.headersSent) fail(400); return; }
    const headers = {host:publicURL.host};
    for (const name of ['accept','accept-language','content-type','cookie','origin','x-csrf-token','x-social-account-id','x-oauth-operation','rsc','next-router-state-tree','next-router-prefetch','next-router-segment-prefetch','next-url']) {
      if (request.headers[name]) headers[name] = request.headers[name];
    }
    if (length) headers['content-length'] = length;
    const proxy = http.request({hostname:target.hostname,port:target.port,path:request.url,method:request.method,headers}, result => {
      response.writeHead(result.statusCode, result.headers);
      result.pipe(response);
    });
    proxy.setTimeout(65000, () => proxy.destroy());
    proxy.on('error', () => { if (!response.headersSent) fail(503); else response.destroy(); });
    response.on('close', () => proxy.destroy());
    proxy.end(Buffer.concat(chunks));
  };
  const server = tls ? https.createServer(tls, handler) : http.createServer(handler);
  server.headersTimeout = 15000;
  server.requestTimeout = 30000;
  server.on('upgrade', (_request, socket) => socket.destroy());
  return server;
}

module.exports = {createGateway, productRoute};

if (require.main === module) {
  const gateway = createGateway({
    origin: process.env.APP_WEB_ORIGIN,
    upstream: 'http://127.0.0.1:13174',
  });
  gateway.listen(18575, '127.0.0.1');
}
