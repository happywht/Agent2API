import { readFileSync } from 'node:fs';
import http from 'node:http';
import { pathToFileURL } from 'node:url';

const HOST = '127.0.0.1';
const LOGIN = '/api/session/login';
const PROVIDERS = {
  'https://codearts.huaweicloud.com/portal/authorize': {
    redirectParameter: 'auth_callback_url',
    callbackPath: '/oauth/callback',
    verifyPortParameter: true,
    acceptsTicket: true,
  },
  'https://auth.openai.com/api/accounts/authorize': {
    redirectParameter: 'redirect_uri',
    callbackPath: '/auth/callback',
    verifyPortParameter: false,
  },
};

function send(response, status, value) {
  const json = typeof value !== 'string';
  const body = Buffer.from(json ? JSON.stringify(value) : value);
  response.writeHead(status, {
    'Content-Type': `${json ? 'application/json' : 'text/plain'}; charset=utf-8`,
    'Content-Length': body.length,
    'Cache-Control': 'no-store',
    'Referrer-Policy': 'no-referrer',
  });
  response.end(body);
}

function callbackTarget(login) {
  const authorization = login?.url || login?.authUrl;
  if (!login?.manualCallback || !authorization || !login.state) return;
  const portal = new URL(authorization);
  const provider = PROVIDERS[portal.origin + portal.pathname];
  if (!provider) return;
  const rawRedirect = portal.searchParams.get(provider.redirectParameter);
  const redirect = new URL(rawRedirect ?? '');
  const port = Number(redirect.port);
  if (
    !Number.isInteger(port) || port < 1024 || port > 65535
    || rawRedirect !== `http://${HOST}:${port}${provider.callbackPath}`
    || (provider.verifyPortParameter && portal.searchParams.get('port') !== String(port))
  ) {
    throw new Error('Invalid loopback callback address');
  }
  return { port, path: provider.callbackPath, acceptsTicket: provider.acceptsTicket };
}

function codeArtsContinuation(nextUrl) {
  if (typeof nextUrl !== 'string' || /[\u0000-\u0020\u007f\\]/.test(nextUrl)) {
    throw new Error('Invalid CodeArts continuation');
  }
  const url = new URL(nextUrl);
  if (url.protocol !== 'https:' || url.port || url.username || url.password
    || (url.hostname !== 'huaweicloud.com' && !url.hostname.endsWith('.huaweicloud.com'))) {
    throw new Error('Invalid CodeArts continuation');
  }
  return nextUrl;
}

function listenForCallback(listeners, postLogin, login, { port, path, acceptsTicket }) {
  const authority = `${HOST}:${port}`;
  const origin = `http://${authority}`;
  let busy = false;
  const server = http.createServer(async (request, response) => {
    if (request.method !== 'GET' || request.headers.host !== authority || !request.url.startsWith(`${path}?`)) {
      send(response, 404, 'Waiting for the authorization callback.');
      return;
    }
    const target = new URL(request.url, origin);
    const parameters = target.searchParams;
    const material = parameters.get('code') || parameters.get('error')
      || (acceptsTicket && (parameters.get('secret') || parameters.get('error_code') || parameters.get('error_description')));
    if (!material || (!acceptsTicket && !parameters.get('state'))) {
      send(response, 404, 'Waiting for the authorization callback.');
      return;
    }
    if (busy) {
      send(response, 409, 'The callback is being processed. Return to Agent2API.');
      return;
    }
    busy = true;
    try {
      const result = await postLogin('callback', { state: login.state, callbackUrl: target.href });
      if (!result || result.accepted === false) {
        send(response, 400, 'The callback was rejected. Check the login status in Agent2API.');
        return;
      }
      if (acceptsTicket && result.nextUrl) {
        response.writeHead(307, {
          Location: codeArtsContinuation(result.nextUrl),
          'Cache-Control': 'no-store',
          'Referrer-Policy': 'no-referrer',
        });
        response.end();
        return;
      }
      send(response, 200, 'Callback received. Return to Agent2API to check the account.');
      server.close();
    } catch {
      if (!response.headersSent) send(response, 502, 'Cannot submit the callback. Retry from Agent2API.');
    } finally {
      busy = false;
    }
  });
  server.headersTimeout = 5000;
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, HOST, () => {
      listeners.add(server);
      const timeout = Math.max(1000, Math.min(Number(login.timeoutMs) || 300000, 300000));
      const timer = setTimeout(() => server.close(), timeout);
      timer.unref();
      server.once('close', () => {
        clearTimeout(timer);
        listeners.delete(server);
      });
      resolve();
    });
  });
}

const dashboard = new URL('./relay-dashboard/', import.meta.url);

async function serveDashboard(req, res, upstreamPort) {
  const file = /^\/api\/relay-ops\/(entry\.js|index\.html|(?:1|7|14)\.json)$/.exec(req.url)?.[1];
  res.setHeader('Cache-Control', 'private, no-store');
  res.setHeader('X-Content-Type-Options', 'nosniff');
  if (!file || req.method !== 'GET') return send(res, 404, 'Not found');
  const cookie = req.headers.cookie?.split(';').map(x => x.trim()).find(x => x.startsWith('agent2api-panel='));
  if (!cookie) return send(res, 401, 'Panel sign-in required');
  try {
    const auth = await fetch(`http://${HOST}:${upstreamPort}/api/routing`, {
      headers: { cookie }, redirect: 'error', signal: AbortSignal.timeout(5000),
    });
    if (!auth.ok || (await auth.json()).success !== true) return send(res, 401, 'Panel sign-in required');
    const json = file.endsWith('.json');
    const body = readFileSync(new URL(json ? 'runtime/' + file : file, dashboard));
    res.setHeader('Content-Type', (json ? 'application/json' : file.endsWith('.js') ? 'text/javascript' : 'text/html') + '; charset=utf-8');
    res.setHeader('Content-Security-Policy', "default-src 'none'; frame-ancestors 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'");
    res.end(body);
  } catch {
    send(res, 503, 'Dashboard temporarily unavailable');
  }
}

export function createPanelProxy({ upstreamPort, adminKey }) {
  const listeners = new Set();
  async function postLogin(operation, payload) {
    const result = await fetch(`http://${HOST}:${upstreamPort}${LOGIN}/${operation}`, {
      method: 'POST',
      headers: { 'x-api-key': adminKey, 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      redirect: 'error',
      signal: AbortSignal.timeout(20000),
    });
    if (!result.ok) return null;
    const reply = await result.json();
    return reply.success === true ? (reply.data ?? {}) : null;
  }

  async function forwardLogin(upstream, response) {
    let login;
    let target;
    try {
      const chunks = [];
      let bytes = 0;
      for await (const chunk of upstream) {
        bytes += chunk.length;
        if (bytes > 1024 * 1024) throw new Error('Login response too large');
        chunks.push(chunk);
      }
      const body = Buffer.concat(chunks);
      if (upstream.statusCode === 200 && upstream.headers['content-type']?.includes('application/json')) {
        login = JSON.parse(body).data;
        target = callbackTarget(login);
        if (target) await listenForCallback(listeners, postLogin, login, target);
      }
      response.writeHead(upstream.statusCode, upstream.headers);
      response.end(body);
    } catch (error) {
      if (login?.state) void postLogin('cancel', { state: login.state }).catch(() => {});
      if (!response.headersSent) {
        const message = target && error?.code === 'EADDRINUSE'
          ? `Local callback port ${target.port} is already in use. Close the app using it and restart the login.`
          : 'Cannot open the local callback port. Restart the login.';
        send(response, 502, { success: false, message });
      } else {
        response.destroy();
      }
    }
  }

  const panel = http.createServer((browser, response) => {
    const port = browser.socket.localPort;
    if (![`${HOST}:${port}`, `localhost:${port}`].includes(browser.headers.host)) {
      send(response, 400, { success: false, message: 'Use the local panel address.' });
      return;
    }
    if (browser.url.startsWith('/api/relay-ops/')) {
      void serveDashboard(browser, response, upstreamPort);
      return;
    }
    const home = browser.method === 'GET' && browser.url.split('?')[0] === '/';
    const loginStart = browser.method === 'POST' && browser.url === `${LOGIN}/start`;
    const headers = { ...browser.headers };
    if (loginStart || home) headers['accept-encoding'] = 'identity';
    const upstream = http.request({
      host: HOST, port: upstreamPort, method: browser.method, path: browser.url, headers,
    }, (result) => {
      if (home && result.statusCode === 200 && result.headers['content-type']?.includes('text/html') && !result.headers['content-encoding']) {
        const chunks = [];
        result.on('data', chunk => chunks.push(chunk));
        result.on('error', () => response.destroy());
        result.on('end', () => {
          const html = Buffer.concat(chunks).toString('utf8').replace(/<\/body>/i,
            '<script defer src="/api/relay-ops/entry.js"></script></body>');
          const out = { ...result.headers, 'cache-control': 'private, no-store' };
          for (const key of ['content-length','transfer-encoding','etag']) delete out[key];
          response.writeHead(200, out);
          response.end(html);
        });
        return;
      }
      if (loginStart) {
        void forwardLogin(result, response);
        return;
      }
      response.writeHead(result.statusCode, result.headers);
      result.on('error', () => response.destroy());
      result.pipe(response);
    });
    upstream.on('error', () => {
      if (!response.headersSent) send(response, 502, { success: false, message: 'Agent2API is unavailable.' });
      else response.destroy();
    });
    response.on('close', () => upstream.destroy());
    browser.pipe(upstream);
  });
  panel.on('close', () => {
    for (const callback of listeners) callback.close();
  });
  return panel;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const envFile = readFileSync('.env', 'utf8');
  const configuredKey = (name) => {
    const value = new RegExp(`^\\s*${name}\\s*=([^\\r\\n]+)`, 'm').exec(envFile)?.[1].trim();
    return value?.replace(/^(['"])(.*)\1$/, '$2');
  };
  const adminKey = process.env.AGENT2API_PROXY_API_KEY
    || configuredKey('AGENT2API_PROXY_API_KEY') || configuredKey('A2_MANAGEMENT_KEY');
  if (!adminKey) throw new Error('Set AGENT2API_PROXY_API_KEY in the deployment .env file.');
  const upstreamPort = Number(process.env.AGENT2API_WEB_UPSTREAM_PORT || 18082);
  const listenPort = Number(process.env.AGENT2API_WEB_LISTEN_PORT || 18080);
  for (const port of [upstreamPort, listenPort]) {
    if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error('Invalid panel port.');
  }
  const panel = createPanelProxy({ upstreamPort, adminKey });
  panel.listen(listenPort, HOST);
}
