// The page owns the USBDevice. Each read promise here reserves one physical
// transfer on the page until the worker consumes that slot in stream order.
import { Capture, CarrierRejected } from './capture.js';
import { hex } from './protocol.js';
import { StreamMask } from './generated-v3.js';

let capture, nextId = 0;
const pending = new Map();
const queue = {bytes: 0, blocks: 0, peakBytes: 0, peakBlocks: 0};

function transfer(type, bytes) {
  const id = nextId++;
  return new Promise(resolve => {
    pending.set(id, resolve);
    self.postMessage({type, id, bytes}, bytes ? [bytes.buffer] : []);
  });
}

function interrupt(error) {
  // STOP can fail after the last display poll, or with polling disabled.
  const snapshot = capture?.run ? capture.snapshot() : undefined;
  self.postMessage({type: 'error', message: error.message, snapshot});
}

self.onmessage = async ({data}) => {
  try {
    if (data.type === 'completion') {
      const resolve = pending.get(data.id);
      pending.delete(data.id);
      if (data.bytes) {
        queue.bytes += data.bytes.length;
        queue.blocks++;
        queue.peakBytes = Math.max(queue.peakBytes, queue.bytes);
        queue.peakBlocks = Math.max(queue.peakBlocks, queue.blocks);
      }
      resolve(data.bytes);
      return;
    }

    const {method, args} = data;
    let value;
    if (method === 'identify') {
      if (capture) throw new Error('Acquisition worker already initialized');
      capture = new Capture({depth: args[0], queue, read: () => transfer('in'),
        consumed(bytes) { queue.bytes -= bytes.length; queue.blocks--; },
        write: bytes => transfer('out', bytes)}, interrupt);
      await capture.identify(args[1]);
      value = {board: capture.board, identity: capture.identity, buildId: capture.buildId, configurations: capture.configurations,
        settings: capture.settings.map(s => ({v3_settings_hex: hex(s.raw),
          gpio_sample_rate_hz: s.stream_mask & StreamMask.GPIO ? s.gpio_sample_rate_hz : 0,
          adc_pair_rate_hz: s.stream_mask & StreamMask.ADC ? s.adc_pair_rate_hz : 0,
          stream_mask: s.stream_mask}))};
    } else {
      if (method === 'start') { queue.peakBytes = queue.bytes; queue.peakBlocks = queue.blocks; }
      value = await capture[method](...args);
    }
    const words = method === 'stop' ? value.snapshot.words : value?.words;
    self.postMessage({type: 'reply', method, value}, words ? [words.buffer] : []);
  } catch (error) {
    if (data.method === 'carrier' && error instanceof CarrierRejected) {
      self.postMessage({type: 'carrier-rejected', message: error.message});
    } else interrupt(error);
  }
};
