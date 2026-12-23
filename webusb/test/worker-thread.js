// Use the browser worker entry point with real structured clones and transfers.
import { parentPort, Worker } from 'node:worker_threads';

export function makeWorker() {
  const worker = new Worker(new URL(import.meta.url));
  worker.on('message', data => worker.onmessage({data}));
  worker.on('error', error => worker.onerror(error));
  return worker;
}

if (parentPort) {
  globalThis.self = parentPort;
  await import('../public/capture-worker.js');
}
