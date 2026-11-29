import { once } from 'node:events';
import { readFileSync } from 'node:fs';
import http from 'node:http';
import https from 'node:https';
import { setTimeout as delay } from 'node:timers/promises';
import { parseArgs } from 'node:util';
import { doneEvent, integer, modelResponse, sseFrame, toolBody } from './fixture.mjs';

const { values } = parseArgs({ options: {
  host: { type: 'string', default: '127.0.0.1' },
  port: { type: 'string', default: '18081' },
  'tls-key': { type: 'string' },
  'tls-cert': { type: 'string' },
} });
const port = integer(values.port, 'port', 1, 65_535);
if (!['127.0.0.1', '::1', '0.0.0.0'].includes(values.host)) {
  throw new Error('Bind the synthetic backend to loopback or an isolated container interface');
}
if (Boolean(values['tls-key']) !== Boolean(values['tls-cert'])) {
  throw new Error('Pass both synthetic TLS files');
}

const streams = { active: 0, completed: 0, disconnected: 0 };
const maxRequestBytes = 2 * 1024 * 1024;

async function collect(request) {
  const chunks = [];
  let length = 0;
  for await (const chunk of request) {
    length += chunk.length;
    if (length > maxRequestBytes) throw new Error('Synthetic input exceeds its fixture limit');
    chunks.push(chunk);
  }
  return Buffer.concat(chunks, length);
}

function send(response, status, type, body) {
  response.writeHead(status, { 'content-type': type, 'content-length': body.length });
  response.end(body);
}

function sendJson(response, status, object) {
  send(response, status, 'application/json', Buffer.from(JSON.stringify(object)));
}

function numberOption(url, key, fallback, min, max) {
  return integer(url.searchParams.get(key) ?? fallback, key, min, max);
}

async function stream(request, response, url) {
  const duration = numberOption(url, 'durationMs', 10_000, 100, 3_600_000);
  const interval = numberOption(url, 'intervalMs', 1_000, 10, 60_000);
  const eventBytes = numberOption(url, 'eventBytes', 256, 128, 65_536);
  const initialDelay = numberOption(url, 'initialDelayMs', 0, 0, 180_000);
  await collect(request);
  const cancellation = new AbortController();
  response.once('close', () => cancellation.abort());
  const signal = cancellation.signal;
  streams.active += 1;
  let completed = false;
  try {
    await delay(initialDelay, undefined, { signal });
    response.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' });
    response.flushHeaders();
    const deadline = performance.now() + duration;
    let sequence = 1;
    let planned = performance.now();
    while (performance.now() < deadline) {
      const frame = sseFrame(sequence, eventBytes);
      if (!response.write(frame)) await once(response, 'drain', { signal });
      sequence += 1;
      planned = Math.max(planned + interval, performance.now());
      await delay(Math.min(planned, deadline) - performance.now(), undefined, { signal });
    }
    response.end(doneEvent);
    completed = true;
    streams.completed += 1;
  } catch (error) {
    if (!signal.aborted) throw error;
  } finally {
    streams.active -= 1;
    if (!completed) streams.disconnected += 1;
  }
}

async function handle(request, response) {
  const url = new URL(request.url, 'http://synthetic.invalid');
  switch (url.pathname) {
    case '/synthetic/health':
      sendJson(response, 200, { ready: true });
      break;
    case '/synthetic/metrics':
      sendJson(response, 200, streams);
      break;
    case '/synthetic/deny': {
      const status = numberOption(url, 'status', 401, 401, 403);
      if (status !== 401 && status !== 403) throw new Error('Unsupported test status');
      if (url.searchParams.get('afterUpload') === 'true') await collect(request);
      else response.setHeader('connection', 'close');
      sendJson(response, status, { error: 'Synthetic upstream rejection' });
      break;
    }
    case '/synthetic/model':
      await collect(request);
      send(response, 200, 'application/json', modelResponse);
      break;
    case '/synthetic/tool':
      await collect(request);
      send(response, 200, 'application/json', toolBody);
      break;
    case '/synthetic/echo': {
      const type = request.headers['content-type'] ?? 'application/octet-stream';
      const body = await collect(request);
      const size = numberOption(url, 'chunkBytes', 0, 0, 65_536);
      if (!size) {
        send(response, 200, type, body);
        break;
      }
      response.writeHead(200, { 'content-type': type, 'content-length': body.length });
      for (let offset = 0; offset < body.length && !response.destroyed; offset += size) {
        response.write(body.subarray(offset, offset + size));
        await delay(2);
      }
      response.end();
      break;
    }
    case '/synthetic/stream':
      await stream(request, response, url);
      break;
    default:
      sendJson(response, 404, { error: 'Unknown synthetic route' });
  }
}

const listener = (request, response) => {
  handle(request, response).catch(() => {
    if (response.headersSent) response.destroy();
    else if (!response.destroyed) sendJson(response, 400, { error: 'Invalid synthetic request' });
  });
};
const server = values['tls-key']
  ? https.createServer({ key: readFileSync(values['tls-key']), cert: readFileSync(values['tls-cert']) }, listener)
  : http.createServer(listener);
server.on('checkContinue', (request, response) => {
  const url = new URL(request.url, 'http://synthetic.invalid');
  if (url.pathname !== '/synthetic/deny' || url.searchParams.get('afterUpload') === 'true') response.writeContinue();
  listener(request, response);
});
server.keepAliveTimeout = 60_000;
server.listen(port, values.host, () => console.log(JSON.stringify({ ready: true, port })));
