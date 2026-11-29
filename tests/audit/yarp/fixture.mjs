import { createHash } from 'node:crypto';

export const modelRequest = syntheticJson(32 * 1024);
export const modelResponse = syntheticJson(8 * 1024);
export const toolBody = syntheticJson(4 * 1024);
export const doneEvent = Buffer.from('event: done\ndata: [DONE]\n\n');

export function syntheticJson(size) {
  const prefix = '{"text":"';
  const suffix = '"}';
  const repeated = 'Review the synthetic repository and explain the requested calculation. ';
  let value = '';
  for (let index = 0; value.length < size; index += 1) {
    const variation = createHash('sha256').update(`synthetic-block-${index}`).digest('hex');
    value += repeated + variation;
  }
  return Buffer.from(prefix + value.slice(0, size - prefix.length - suffix.length) + suffix);
}

export function sseFrame(number, size) {
  const prefix = `id: ${number}\nevent: message\ndata: {"text":"`;
  const suffix = '"}\n\n';
  const digest = createHash('sha256').update(`synthetic-response-${number}`).digest('hex');
  const count = size - prefix.length - suffix.length;
  if (count < 0) throw new RangeError('SSE frame size is smaller than its headers');
  return Buffer.from(prefix + digest.repeat(Math.ceil(count / digest.length)).slice(0, count) + suffix);
}

export function integer(value, name, min, max) {
  const parsed = Number(value);
  if (!Number.isSafeInteger(parsed) || parsed < min || parsed > max) {
    throw new RangeError(`${name} must be an integer from ${min} to ${max}`);
  }
  return parsed;
}
