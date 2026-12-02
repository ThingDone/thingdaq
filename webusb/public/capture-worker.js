// The page owns the USBDevice. Each read promise here reserves one physical
// transfer on the page until the worker consumes that slot in stream order.
import { Capture } from './capture.js';

let capture, nextId = 0;
const pending = new Map();

function transfer(type, bytes) {
  const id = nextId++;
  return new Promise(resolve => {
    pending.set(id, resolve);
    self.postMessage({type, id, bytes}, bytes ? [bytes.buffer] : []);
  });
}

self.onmessage = async ({data}) => {
  try {
    if (data.type === 'completion') {
      const resolve = pending.get(data.id);
      pending.delete(data.id);
      resolve(data.bytes);
      return;
    }

    const {method, args} = data;
    let value;
    if (method === 'identify') {
      if (capture) throw new Error('Acquisition worker already initialized');
      capture = new Capture({depth: args[0], read: () => transfer('in'),
        write: bytes => transfer('out', bytes)}, error => self.postMessage({type: 'error', message: error.message}));
      await capture.identify();
      value = {identity: capture.identity, configurations: capture.configurations};
    } else {
      value = await capture[method](...args);
    }
    const words = method === 'stop' ? value.snapshot.words : value?.words;
    self.postMessage({type: 'reply', method, value}, words ? [words.buffer] : []);
  } catch (error) {
    self.postMessage({type: 'error', message: error.message});
  }
};
