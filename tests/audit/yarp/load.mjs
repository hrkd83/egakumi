import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import http from 'node:http';
import https from 'node:https';
import { StringDecoder } from 'node:string_decoder';
import { setTimeout as delay } from 'node:timers/promises';
import { parseArgs } from 'node:util';
import { doneEvent, integer, modelRequest, modelResponse, sseFrame, syntheticJson, toolBody } from './fixture.mjs';

const { values, positionals } = parseArgs({ allowPositionals: true, options: {
  backend: { type: 'string', default: 'http://127.0.0.1:18081' },
  proxy: { type: 'string', default: 'http://127.0.0.1:18080' },
  target: { type: 'string' },
  phase: { type: 'string', default: 'available' },
  connections: { type: 'string', default: '500' },
  seconds: { type: 'string', default: '900' },
  rps: { type: 'string', default: '20' },
  'stream-seconds': { type: 'string' },
  'event-ms': { type: 'string', default: '1000' },
  'event-bytes': { type: 'string', default: '256' },
  'ramp-seconds': { type: 'string', default: '5' },
  'progress-seconds': { type: 'string', default: '30' },
} });
const [operation = 'smoke'] = positionals;
const agents = { 'http:': new http.Agent({ keepAlive: true }), 'https:': new https.Agent({ keepAlive: true }) };
const fixtureSecret = 'synthetic-credential-for-probe-only';
const markedSecret = `[[EGAKUMI-PROBE-SECRET]]${fixtureSecret}[[/EGAKUMI-PROBE-SECRET]]`;

function origin(value) {
  const url = new URL(value);
  const syntheticHost = ['127.0.0.1', '[::1]', 'localhost'].includes(url.hostname)
    || /^[a-z][a-z0-9-]*$/u.test(url.hostname);
  assert.ok(syntheticHost && (url.protocol === 'http:' || url.protocol === 'https:')
    && !url.username && !url.password && url.pathname === '/' && !url.search && !url.hash,
  'Pass a loopback or isolated-container HTTP(S) origin');
  return url;
}

function sha256(value) {
  return createHash('sha256').update(value).digest('hex');
}

function exchange(base, path, {
  method = 'GET', body, headers = {}, stream, timeout = 15_000, pieces, expectContinue = false, keepUploadOpen = false,
} = {}) {
  const url = new URL(path, base);
  const client = url.protocol === 'https:' ? https : http;
  const started = performance.now();
  return new Promise((resolve, reject) => {
    const chunks = [];
    const decoder = stream ? new StringDecoder('utf8') : undefined;
    const streamHash = stream?.verifyBytes ? createHash('sha256') : undefined;
    let pending = '';
    let outputBytes = 0;
    let firstEventMs;
    let previousEvent;
    let maximumGapMs = 0;
    let events = 0;
    let terminal = false;
    let sequenceError = false;
    let settled = false;
    let response;
    let uploadedBytes = 0;
    const request = client.request(url, { method, headers, agent: agents[url.protocol] });
    const timer = setTimeout(() => request.destroy(new Error('Synthetic request deadline exceeded')), timeout);

    function finish(error, cancelled = false) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (error) {
        reject(error);
        return;
      }
      resolve({ status: response.statusCode, headers: response.headers,
        body: stream ? undefined : Buffer.concat(chunks, outputBytes),
        inputBytes: uploadedBytes, outputBytes, firstEventMs, maximumGapMs, events, terminal,
        sequenceError, cancelled, streamHash: streamHash?.digest('hex'), elapsedMs: performance.now() - started });
    }

    request.on('error', finish);
    request.on('response', (message) => {
      response = message;
      message.on('aborted', () => finish(new Error('Synthetic response was interrupted')));
      message.on('error', finish);
      message.on('data', (chunk) => {
        outputBytes += chunk.length;
        if (!stream && outputBytes > 16 * 1024 * 1024) {
          request.destroy(new Error('Synthetic response exceeded its fixture limit'));
          return;
        }
        if (!stream) {
          chunks.push(chunk);
          return;
        }
        streamHash?.update(chunk);
        pending += decoder.write(chunk);
        let delimiter;
        while ((delimiter = pending.indexOf('\n\n')) !== -1) {
          const frame = pending.slice(0, delimiter);
          pending = pending.slice(delimiter + 2);
          if (frame === 'event: done\ndata: [DONE]') {
            terminal = true;
            continue;
          }
          events += 1;
          const match = /^id: (\d+)\nevent: message\ndata: /u.exec(frame);
          if (!match || Number(match[1]) !== events || terminal) sequenceError = true;
          const arrived = performance.now();
          if (events === 1) {
            firstEventMs = arrived - started;
            stream.started?.();
          } else {
            maximumGapMs = Math.max(maximumGapMs, arrived - previousEvent);
          }
          previousEvent = arrived;
          if (events === stream.cancelAfter) {
            finish(null, true);
            request.destroy();
            return;
          }
        }
      });
      message.on('end', () => {
        if (stream && (pending || decoder.end())) sequenceError = true;
        finish(null);
        if (!request.writableEnded) request.destroy();
      });
    });

    async function upload() {
      if (pieces) {
        for (const piece of pieces) {
          if (settled) return;
          request.write(piece.bytes);
          uploadedBytes += piece.bytes.length;
          if (piece.delay) await delay(piece.delay);
        }
        if (!settled && !keepUploadOpen) request.end();
      } else if (!settled) {
        uploadedBytes = body?.length ?? 0;
        request.end(body);
      }
    }
    const startUpload = () => { upload().catch((error) => request.destroy(error)); };
    if (expectContinue) {
      request.once('continue', startUpload);
      request.flushHeaders();
    } else {
      startUpload();
    }
  });
}

function submit(base, path, body, options = {}) {
  return exchange(base, path, { method: 'POST', body, ...options,
    headers: { 'content-type': 'application/json', 'content-length': body.length, ...options.headers } });
}

async function json(base, path, options) {
  const response = await exchange(base, path, options);
  assert.equal(response.status, 200, `Expected JSON at ${path}`);
  return JSON.parse(response.body);
}

async function available(base, enabled) {
  const response = await exchange(base, `/probe/control?available=${enabled}`, { method: 'POST' });
  assert.equal(response.status, 204, 'The synthetic sink control did not accept the change');
}

async function awaitValue(callback, message, timeout = 10_000) {
  const deadline = performance.now() + timeout;
  while (performance.now() < deadline) {
    const result = await callback();
    if (result) return result;
    await delay(50);
  }
  throw new Error(message);
}

async function sinkDrained(base) {
  const metrics = await json(base, '/probe/metrics');
  return metrics.transport.inFlight === 0 && metrics.capture.queueDepth === 0 && !metrics.capture.receiverBusy;
}

function proofOptions() {
  return { headers: { 'x-probe-capture-proof': 'true' } };
}

async function proof(base, response, ready) {
  const id = response.headers['x-probe-request-id'];
  assert.match(id, /^[a-z0-9-]+$/iu, 'The probe did not issue a request ID');
  return awaitValue(async () => {
    const result = await exchange(base, `/probe/proof/${id}`);
    if (result.status === 404) return null;
    assert.equal(result.status, 200, 'Read the bounded proof for the synthetic fixture');
    const value = JSON.parse(result.body);
    return ready(value.directions) ? value.directions : null;
  }, 'The capture proof did not reach the expected state');
}

function assertProof(direction, expected, redactions = 0) {
  assert.ok(direction.complete, 'Expected all fragments and the terminal record');
  assert.equal(direction.bytes, expected.length);
  assert.equal(direction.sha256.toLowerCase(), sha256(expected));
  assert.equal(direction.redactions, redactions);
  assert.equal(direction.missingFragments, 0);
}

function equalResponse(actual, reference, status = 200) {
  assert.equal(actual.status, status);
  assert.equal(actual.status, reference.status);
  assert.equal(actual.headers['content-type'], reference.headers['content-type']);
  assert.deepEqual(actual.body, reference.body);
}

function assertSse(result, minimumEvents = 1) {
  assert.equal(result.status, 200);
  assert.match(result.headers['content-type'], /^text\/event-stream\b/u);
  assert.ok(result.terminal && !result.sequenceError, 'SSE sequence or terminal event was lost');
  assert.ok(result.events >= minimumEvents, 'SSE stopped before the minimum number of events');
}

function assertStreamBytes(result, frameSize) {
  const expected = createHash('sha256');
  for (let number = 1; number <= result.events; number += 1) expected.update(sseFrame(number, frameSize));
  expected.update(doneEvent);
  assert.equal(result.streamHash, expected.digest('hex'), 'The SSE byte stream was altered');
}

async function smoke(backend, proxy) {
  await available(proxy, true);
  const fixture = Buffer.from(JSON.stringify({ input: `合成試験 ${markedSecret} 継続確認` }));
  const sanitized = Buffer.from(fixture.toString().replace(markedSecret, '[REDACTED]'));
  const early = fixture.indexOf('[[EGAKUMI') + 9;
  const later = fixture.indexOf(fixtureSecret) + 7;
  const options = { ...proofOptions(), pieces: [
    { bytes: fixture.subarray(0, early), delay: 20 },
    { bytes: fixture.subarray(early, later), delay: 20 },
    { bytes: fixture.subarray(later) },
  ] };
  const direct = await submit(backend, '/synthetic/echo?chunkBytes=7', fixture);
  const proxied = await submit(proxy, '/synthetic/echo?chunkBytes=7', fixture, options);
  equalResponse(proxied, direct);
  const sanitizedProof = await proof(proxy, proxied, (body) => body?.request?.complete && body?.response?.complete);
  assertProof(sanitizedProof.request, sanitized, 1);
  assertProof(sanitizedProof.response, sanitized, 1);

  const largeBody = syntheticJson(256 * 1024);
  const split = await submit(proxy, '/synthetic/echo', largeBody, proofOptions());
  assert.deepEqual(split.body, largeBody);
  const largeProof = await proof(proxy, split, (body) => body?.request?.complete && body?.response?.complete);
  assertProof(largeProof.request, largeBody);
  assertProof(largeProof.response, largeBody);
  assert.ok(largeProof.request.receivedFragments > 1, 'The large request must be split');
  assert.ok(largeProof.response.receivedFragments > 1, 'The large response must be split');

  for (const status of [401, 403]) {
    const path = `/synthetic/deny?status=${status}&afterUpload=true`;
    const expected = await submit(backend, path, fixture);
    const rejected = await submit(proxy, path, fixture, proofOptions());
    equalResponse(rejected, expected, status);
    const rejectedProof = await proof(proxy, rejected, (body) => body?.request?.complete && body?.response?.complete);
    assertProof(rejectedProof.request, sanitized, 1);
    assertProof(rejectedProof.response, expected.body);
  }
  const prefix = largeBody.subarray(0, 512);
  const earlyOptions = { expectContinue: true, keepUploadOpen: true, timeout: 5_000,
    headers: { ...proofOptions().headers, expect: '100-continue' }, pieces: [{ bytes: prefix }] };
  const directEarly = await submit(backend, '/synthetic/deny?status=401', largeBody, earlyOptions);
  const earlyResponse = await submit(proxy, '/synthetic/deny?status=401', largeBody, earlyOptions);
  assert.equal(earlyResponse.status, 401);
  assert.ok(earlyResponse.inputBytes <= prefix.length, 'An upstream early rejection must not require the whole upload');
  equalResponse(earlyResponse, directEarly, 401);
  const earlyProof = await proof(proxy, earlyResponse, (body) => body?.request?.receivedEndMarker && body?.response?.complete);
  assert.ok(earlyProof.request.bytes <= earlyResponse.inputBytes);
  assert.equal(earlyProof.request.sha256.toLowerCase(), sha256(prefix.subarray(0, earlyProof.request.bytes)));
  assert.equal(earlyProof.request.complete, false);
  assertProof(earlyProof.response, directEarly.body);

  const bearerValue = 'probe-synthetic-bearer-value';
  const syntheticBearer = Buffer.from(JSON.stringify({ text: `Authorization: Bearer ${bearerValue}` }));
  const sanitizedBearer = Buffer.from(syntheticBearer.toString().replace(bearerValue, '[REDACTED]'));
  const bearerResult = await submit(proxy, '/synthetic/echo?chunkBytes=4', syntheticBearer, proofOptions());
  assert.deepEqual(bearerResult.body, syntheticBearer);
  const bearerProof = await proof(proxy, bearerResult, (body) => body?.request?.complete && body?.response?.complete);
  assertProof(bearerProof.request, sanitizedBearer, 1);
  assertProof(bearerProof.response, sanitizedBearer, 1);

  const path = '/synthetic/stream?durationMs=500&intervalMs=50&eventBytes=256&initialDelayMs=100';
  const directSse = await submit(backend, path, modelRequest, { stream: { verifyBytes: true } });
  const proxiedSse = await submit(proxy, path, modelRequest, { stream: { verifyBytes: true } });
  assertSse(directSse, 5);
  assertSse(proxiedSse, 5);
  assertStreamBytes(directSse, 256);
  assertStreamBytes(proxiedSse, 256);
  assert.ok(proxiedSse.maximumGapMs < 300, 'SSE was buffered or paused during the smoke test');
  const previousCancel = (await json(backend, '/synthetic/metrics')).disconnected;
  const cancelled = await submit(proxy, '/synthetic/stream?durationMs=5000&intervalMs=50', modelRequest,
    { stream: { cancelAfter: 3 } });
  assert.ok(cancelled.cancelled && cancelled.events === 3 && !cancelled.terminal);
  await awaitValue(async () => (await json(backend, '/synthetic/metrics')).disconnected > previousCancel,
    'The upstream did not observe the disconnected subscriber');

  const beforeBinary = (await json(proxy, '/probe/metrics')).capture;
  const binary = Buffer.from([0, 127, 128, 255]);
  const binaryResult = await submit(proxy, '/synthetic/echo', binary,
    { headers: { 'content-type': 'application/octet-stream' } });
  assert.deepEqual(binaryResult.body, binary);
  const afterBinary = (await json(proxy, '/probe/metrics')).capture;
  assert.ok(afterBinary.skippedBodies >= beforeBinary.skippedBodies + 2, 'Binary capture was not skipped');

  const beforePause = (await json(proxy, '/probe/metrics')).capture;
  await available(proxy, false);
  let unavailableRequests = 0;
  try {
    const saturationBody = syntheticJson(512 * 1024);
    for (let attempt = 0; attempt < 24; attempt += 1) {
      const results = await Promise.all(Array.from({ length: 4 }, () => submit(proxy, '/synthetic/echo', saturationBody)));
      unavailableRequests += results.length;
      for (const result of results) {
        assert.equal(result.status, 200);
        assert.deepEqual(result.body, saturationBody);
      }
      const state = (await json(proxy, '/probe/metrics')).capture;
      if (state.droppedFragments > beforePause.droppedFragments) break;
    }
    const afterPause = (await json(proxy, '/probe/metrics')).capture;
    assert.ok(afterPause.droppedFragments > beforePause.droppedFragments, 'A saturated queue must report gaps');
    assert.ok(afterPause.peakQueueDepth <= afterPause.queueCapacity, 'The simulated queue exceeded its bound');
    assertSse(await submit(proxy, path, modelRequest, { stream: {} }), 5);
  } finally {
    await available(proxy, true);
  }
  await awaitValue(() => sinkDrained(proxy), 'The sink did not drain after restoration');
  const recovered = await submit(proxy, '/synthetic/echo', fixture, proofOptions());
  await proof(proxy, recovered, (body) => body?.request?.complete && body?.response?.complete);
  return {
    checked: ['http-round-trip', 'redaction-across-chunks', 'decompressed-large-body', 'rejections', 'early-response',
      'sse-timing-and-cancellation', 'binary-skip', 'sink-outage', 'sink-recovery'],
    firstSseMs: round(proxiedSse.firstEventMs), maximumSseGapMs: round(proxiedSse.maximumGapMs),
    unavailableRequests, metrics: await json(proxy, '/probe/metrics'),
  };
}

function round(value) {
  return Math.round(value * 100) / 100;
}

function latency(values) {
  values.sort((first, second) => first - second);
  const percentile = (ratio) => values.length ? round(values[Math.ceil(ratio * values.length) - 1]) : null;
  return { p50: percentile(0.50), p95: percentile(0.95), p99: percentile(0.99) };
}

function diffMetrics(before, after) {
  if (!before || !after) return null;
  const difference = (previous, current, fields) => Object.fromEntries(fields
    .filter((field) => typeof current[field] === 'number' && typeof previous[field] === 'number')
    .map((field) => [field, current[field] - previous[field]]));
  return { capture: difference(before.capture, after.capture, ['observedBytes', 'capturedBytes', 'compressedBytes',
    'droppedBytes', 'queuedFragments', 'deliveredFragments', 'droppedFragments', 'redactions', 'captureStarted',
    'captureCompleted', 'incompleteCaptures', 'skippedBodies', 'receivedTerminalCount', 'droppedTerminals']),
  transport: difference(before.transport, after.transport, ['completed', 'forwardingFailures', 'cancelled', 'observerFailures']),
  runtime: { cpuSeconds: round(after.runtime.cpuSeconds - before.runtime.cpuSeconds),
    memoryBytes: after.runtime.memoryBytes, peakWorkingSetBytes: after.runtime.peakWorkingSetBytes },
  queueCapacity: after.capture.queueCapacity, peakQueueDepth: after.capture.peakQueueDepth,
  remainingQueueDepth: after.capture.queueDepth };
}

async function benchmark(target) {
  const phase = values.phase;
  assert.ok(['direct', 'off', 'available', 'unavailable'].includes(phase), 'Unknown workload phase');
  const connections = integer(values.connections, 'connections', 1, 4_000);
  const seconds = integer(values.seconds, 'seconds', 1, 3_500);
  const streamSeconds = values['stream-seconds'] === undefined ? null
    : integer(values['stream-seconds'], 'stream-seconds', 1, 3_500);
  const rps = integer(values.rps, 'rps', 1, 2_000);
  const interval = integer(values['event-ms'], 'event-ms', 10, 60_000);
  const frameSize = integer(values['event-bytes'], 'event-bytes', 128, 65_536);
  const ramp = integer(values['ramp-seconds'], 'ramp-seconds', 0, 60) * 1_000;
  const progressInterval = integer(values['progress-seconds'], 'progress-seconds', 1, 600) * 1_000;
  const duration = streamSeconds ? streamSeconds * 1_000 : seconds * 1_000 + ramp + Math.max(2_000, 3 * interval);
  assert.ok(duration <= 3_600_000, 'The requested stream and ramp exceed the synthetic backend limit');
  if (phase === 'available' || phase === 'unavailable') await available(target, phase === 'available');
  const metricsBefore = phase === 'direct' ? null : await json(target, '/probe/metrics');

  const sse = { successes: 0, failures: 0, cancelled: 0, events: 0, uploadBytes: 0, downloadBytes: 0,
    firstEventTimes: [], gaps: [], active: 0, peak: 0, simultaneousMs: 0, fullSince: null };
  const ordinary = { started: 0, successes: 0, failures: 0, missed: 0,
    uploadBytes: 0, downloadBytes: 0, elapsedTimes: [] };
  let stopAt = Infinity;
  let entered = 0;
  let waitForFirst;
  const allFirst = new Promise((resolve) => { waitForFirst = resolve; });
  const steadyStreamPath = `/synthetic/stream?durationMs=${duration}&intervalMs=${interval}&eventBytes=${frameSize}`;

  function countOpen(delta) {
    if (sse.fullSince !== null) {
      sse.simultaneousMs += performance.now() - sse.fullSince;
      sse.fullSince = null;
    }
    sse.active += delta;
    sse.peak = Math.max(sse.peak, sse.active);
    if (sse.active === connections) sse.fullSince = performance.now();
  }

  async function runStreamSlot(index) {
    await delay(Math.floor(index * ramp / connections));
    let first = true;
    do {
      let open = false;
      const enter = () => {
        if (!first) return;
        first = false;
        entered += 1;
        if (entered === connections) waitForFirst();
      };
      try {
        const result = await submit(target, steadyStreamPath, modelRequest, { timeout: duration + 30_000, stream: {
          started() { open = true; countOpen(1); enter(); },
        } });
        assertSse(result);
        sse.successes += 1;
        sse.events += result.events;
        sse.uploadBytes += result.inputBytes;
        sse.downloadBytes += result.outputBytes;
        sse.firstEventTimes.push(result.firstEventMs);
        sse.gaps.push(result.maximumGapMs);
      } catch {
        sse.failures += 1;
        if (streamSeconds) await delay(100);
      } finally {
        if (open) countOpen(-1);
        enter();
      }
    } while (streamSeconds && performance.now() < stopAt);
  }

  const streamSlots = Array.from({ length: connections }, (_, index) => runStreamSlot(index));
  try {
    await Promise.race([allFirst, delay(ramp + 30_000, undefined, { ref: false }).then(() => {
      throw new Error('The load generator did not receive initial SSE events in time');
    })]);
    const steadyStart = performance.now();
    stopAt = steadyStart + seconds * 1_000;
    if (!streamSeconds) assert.equal(sse.active, connections, 'The initial SSE set did not reach the requested concurrency');
    const pending = new Set();
    const progress = setInterval(() => console.error(JSON.stringify({ phase, seconds: round((performance.now() - steadyStart) / 1_000),
      openSse: sse.active, httpSucceeded: ordinary.successes, httpFailed: ordinary.failures, sseFailed: sse.failures })), progressInterval);
    try {
      for (let index = 0; index < rps * seconds; index += 1) {
        const scheduled = steadyStart + index * 1_000 / rps;
        if (performance.now() < scheduled) await delay(scheduled - performance.now());
        if (performance.now() > stopAt || pending.size >= Math.max(100, rps * 15)) {
          ordinary.missed += 1;
          continue;
        }
        ordinary.started += 1;
        const model = index % 5 !== 0;
        const task = submit(target, model ? '/synthetic/model' : '/synthetic/tool', model ? modelRequest : toolBody)
          .then((result) => {
            assert.equal(result.status, 200);
            assert.deepEqual(result.body, model ? modelResponse : toolBody);
            ordinary.successes += 1;
            ordinary.uploadBytes += result.inputBytes;
            ordinary.downloadBytes += result.outputBytes;
            ordinary.elapsedTimes.push(result.elapsedMs);
          }).catch(() => { ordinary.failures += 1; }).finally(() => { pending.delete(task); });
        pending.add(task);
      }
      await Promise.all(pending);
      await Promise.all(streamSlots);
    } finally {
      clearInterval(progress);
    }
  } finally {
    stopAt = 0;
    if (phase === 'unavailable') await available(target, true);
  }

  if (phase !== 'direct') await awaitValue(() => sinkDrained(target), 'The audit sink did not drain after the benchmark');
  const metricsAfter = phase === 'direct' ? null : await json(target, '/probe/metrics');
  const { elapsedTimes, ...httpTotals } = ordinary;
  const { firstEventTimes, gaps, active, fullSince, ...sseTotals } = sse;
  const result = { phase, requested: { connections, seconds, rps, streamSeconds, interval, frameSize, ramp },
    http: { ...httpTotals, latencyMs: latency(elapsedTimes) },
    sse: { ...sseTotals, active, fullSeconds: round(sse.simultaneousMs / 1_000),
      firstEventMs: latency(firstEventTimes), maximumGapByConnectionMs: latency(gaps) },
    proxyMetrics: diffMetrics(metricsBefore, metricsAfter) };
  const failures = [];
  if (ordinary.failures || ordinary.missed || sse.failures || sse.peak !== connections
    || (!streamSeconds && sse.simultaneousMs / 1_000 < seconds)) failures.push('traffic');
  if (result.proxyMetrics) {
    const { transport, capture, remainingQueueDepth } = result.proxyMetrics;
    const completed = ordinary.successes + sse.successes;
    if (transport.completed !== completed || transport.forwardingFailures || transport.cancelled
      || transport.observerFailures) failures.push('proxy-transport');
    if (phase === 'off' && (capture.observedBytes || capture.captureStarted)) failures.push('audit-state');
    if (phase === 'available') {
      const bytes = ordinary.uploadBytes + ordinary.downloadBytes + sse.uploadBytes + sse.downloadBytes;
      if (capture.observedBytes !== bytes || capture.capturedBytes !== bytes
        || capture.captureStarted !== completed * 2 || capture.captureCompleted !== completed * 2
        || capture.receivedTerminalCount !== completed * 2 || capture.queuedFragments !== capture.deliveredFragments
        || capture.incompleteCaptures || capture.skippedBodies || capture.droppedBytes
        || capture.droppedFragments || capture.droppedTerminals || remainingQueueDepth) failures.push('audit-capture');
    }
  }
  result.failures = failures;
  if (failures.length > 0) process.exitCode = 1;
  return result;
}

try {
  assert.equal(positionals.length, 1, 'Choose smoke or benchmark');
  const backend = origin(values.backend);
  const proxy = origin(values.proxy);
  const target = values.target ? origin(values.target) : values.phase === 'direct' ? backend : proxy;
  if (operation === 'smoke') console.log(JSON.stringify(await smoke(backend, proxy), null, 2));
  else if (operation === 'benchmark') console.log(JSON.stringify(await benchmark(target), null, 2));
  else throw new Error('Choose smoke or benchmark');
} finally {
  for (const agent of Object.values(agents)) agent.destroy();
}
