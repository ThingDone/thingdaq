// Use the browser worker entry point with real structured clones and transfers.
import { parentPort } from 'node:worker_threads';

globalThis.self = parentPort;
await import('../public/capture-worker.js');
