const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const {EventEmitter} = require('node:events');
const {productRoute, createGateway} = require('./gateway.cjs');

test('browser entrypoint excludes operator, email, previews and direct backend routes', () => {
  for (const path of ['/dev/operator','/operator/access','/__preview','/api/preview','/api/trends-preview','/api/auth/email/start','/api/auth/email/complete','/api/auth/pilot/login','/api/auth/dev-login','/api/v1/workspace/status','/docs','/health']) {
    for (const method of ['GET','POST','HEAD']) assert.equal(productRoute(method,path),false, `${method} ${path}`);
  }
  for (const [method,path] of [['GET','/'],['GET','/legal/privacy'],['GET','/api/auth/session'],['GET','/api/auth/legal/pending'],['POST','/api/auth/instagram/start'],['POST','/api/auth/legal/pending/accept'],['GET','/api/workspace/studio/history']]) assert.equal(productRoute(method,path),true);
});

test('gateway requires exact HTTPS origin and loopback-only upstream', () => {
  for (const config of [
    {origin:'http://localhost',upstream:'http://127.0.0.1:3000'},
    {origin:'https://localhost/',upstream:'http://127.0.0.1:3000'},
    {origin:'https://localhost',upstream:'http://example.com:3000'},
    {origin:'https://localhost',upstream:'http://127.0.0.1:3000/private'},
  ]) assert.throws(() => createGateway(config));
});

test('public transport cannot start imports, analysis or provider discovery', () => {
  const id = '11111111-1111-4111-8111-111111111111';
  for (const path of [`/api/instagram/${id}/import`, '/api/instagram/start', '/api/instagram/add', '/api/instagram/complete', `/api/instagram/${id}/disconnect`, '/api/workspace/studio/analyze', `/api/workspace/content/${id}/retry-analysis`, '/api/workspace/trends/instagram-hashtags/search', '/api/workspace/trends/ideas', '/api/workspace/debug']) {
    for (const method of ['GET', 'POST']) assert.equal(productRoute(method, path), false, `${method} ${path}`);
  }
  assert.equal(productRoute('GET', `/api/workspace/studio/notes/${id}`), true);
  assert.equal(productRoute('POST', `/api/workspace/studio/notes/${id}/generate`), true);
  assert.equal(productRoute('POST', '/api/workspace/studio/history'), false);
});

test('team mode opens owned consent and bounded catalog commands only', () => {
  const id = '11111111-1111-4111-8111-111111111111';
  for (const path of ['/api/instagram/start', '/api/instagram/complete', `/api/instagram/${id}/import`, `/api/instagram/${id}/disconnect`, '/api/workspace/studio/analyze']) {
    assert.equal(productRoute('POST', path, true), true);
    assert.equal(productRoute('GET', path, true), false);
  }
  for (const path of ['/api/instagram/add', `/api/workspace/content/${id}/retry-analysis`, '/api/workspace/trends/instagram-hashtags/search', '/operator/instagram-service/callback']) {
    assert.equal(productRoute('POST', path, true), false);
  }
});

test('trends are unavailable through both product gateways', () => {
  const id = '11111111-1111-4111-8111-111111111111';
  for (const path of ['/trends-preview', '/trends/example.png', '/api/workspace/trends', '/api/workspace/trends/instagram-search', '/api/workspace/trends/library', `/api/workspace/trends/library/${id}/ideas`]) {
    for (const method of ['GET', 'HEAD', 'POST']) {
      assert.equal(productRoute(method, path, true), false);
      assert.equal(productRoute(method, path, false), false);
    }
  }
});

test('malformed absolute targets cannot crash the gateway', async () => {
  const server=createGateway({origin:'https://localhost',upstream:'http://127.0.0.1:3000'});
  const handler=server.listeners('request')[0];
  for (const url of ['http://[','//untrusted.invalid/','/\\untrusted.invalid/']) {
    let status;
    await handler({url,method:'GET',headers:{host:'localhost'},headersDistinct:{host:['localhost']}}, {
      writeHead(value) { status=value; }, end() {},
    });
    assert.equal(status,404);
  }
});

test('gateway strips spoofed identity and proxy headers before the Next.js proxy', async t => {
  let forwarded;
  t.mock.method(http, 'request', options => {
    forwarded = options;
    return Object.assign(new EventEmitter(), {setTimeout() {}, end() {}, destroy() {}});
  });
  const server = createGateway({origin: 'https://public.trycloudflare.com', upstream: 'http://127.0.0.1:3000'});
  await server.listeners('request')[0]({
    url: '/api/workspace/accounts', method: 'GET',
    headersDistinct: {host: ['public.trycloudflare.com']},
    headers: {host: 'public.trycloudflare.com', cookie: '__Host-superapp_session=test-only',
      'x-forwarded-host': 'localhost', 'x-forwarded-proto': 'http', forwarded: 'host=localhost',
      'x-superapp-pilot-host': 'localhost', authorization: 'Bearer test-only',
      'x-user-id': 'untrusted', 'x-creator-id': 'untrusted'},
    async *[Symbol.asyncIterator]() {},
  }, {on() {}});
  assert.deepEqual(forwarded.headers, {host: 'public.trycloudflare.com', cookie: '__Host-superapp_session=test-only'});
});
