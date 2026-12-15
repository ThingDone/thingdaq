import { CarrierRejected } from './capture.js';
import { deadline } from './usb.js';
import { requireWire } from './protocol.js';

export class Acquisition {
  calls = new Map();
  configurations = [];
  reads = 0;
  writing = false;

  constructor(session, interrupted, {depth = 4, transferBytes = 16384} = {},
      makeWorker = () => new Worker(new URL('./capture-worker.js', import.meta.url), {type: 'module'})) {
    requireWire(Number.isInteger(depth) && depth >= 1 && depth <= 8, 'Use 1 to 8 USB IN transfers');
    requireWire(Number.isInteger(transferBytes) && transferBytes > 0 && transferBytes <= 65536 &&
      transferBytes % session.endpoints.packetSize === 0, 'USB transfer size must be packet-aligned and at most 64 KiB');
    this.session = session;
    this.device = session.device;
    this.depth = depth;
    this.transferBytes = transferBytes;
    this.interrupted = interrupted;
    this.worker = makeWorker();
    this.worker.onmessage = event => this.message(event.data).catch(error => this.fail(error));
    this.worker.onerror = event => this.fail(new Error(event.message || 'Acquisition worker failed'));
    this.worker.onmessageerror = () => this.fail(new Error('Invalid acquisition worker message'));
  }

  async call(method, ...args) {
    requireWire(!this.closed && !this.calls.has(method), 'Session closed or operation pending');
    // Only a display poll can overlap a protocol command.
    requireWire(method === 'snapshot' || [...this.calls.keys()].every(key => key === 'snapshot'), 'Command pending');
    const reply = new Promise((resolve, reject) => this.calls.set(method, {resolve, reject}));
    try {
      this.worker.postMessage({method, args});
      return await deadline(reply, 12000, 'Acquisition worker deadline exceeded');
    } catch (error) {
      if (method !== 'carrier' || !(error instanceof CarrierRejected)) this.fail(error);
      throw error;
    } finally {
      this.calls.delete(method);
    }
  }

  async message(data) {
    if (this.closed) return;
    this.session.checkLease();
    if (data.type === 'carrier-rejected') {
      const pending = this.calls.get('carrier');
      requireWire(pending, 'Unexpected carrier rejection');
      pending.reject(new CarrierRejected(data.message));
      return;
    }
    if (data.type === 'error') {
      const error = new Error(data.message);
      if (data.snapshot) error.snapshot = this.metrics(data.snapshot);
      throw error;
    }
    if (data.type === 'reply') {
      this.calls.get(data.method)?.resolve(data.value);
      return;
    }
    let bytes;
    if (data.type === 'in') {
      requireWire(this.reads < this.depth, 'USB IN pool exhausted');
      this.reads++;
      if (this.measurement) this.measurement.peakReads = Math.max(this.measurement.peakReads, this.reads);
      try {
        const result = await this.session.track(this.device.transferIn(this.session.endpoints.in, this.transferBytes));
        if (this.closed) return;
        const view = result.data;
        requireWire(result.status === 'ok' && view && view.byteLength <= this.transferBytes,
          'Invalid bulk IN completion (' + result.status + ')');
        if (this.measurement) {
          this.measurement.wireBytes += BigInt(view.byteLength);
          this.measurement.lengths[32 - Math.clz32(view.byteLength)]++;
        }
        bytes = new Uint8Array(view.buffer, view.byteOffset, view.byteLength);
        if (bytes.byteLength !== bytes.buffer.byteLength) bytes = bytes.slice();
      } finally { this.reads--; }
    } else {
      requireWire(data.type === 'out' && !this.writing && data.bytes.length <= this.transferBytes,
        'Invalid or overlapping bulk OUT');
      this.writing = true;
      try {
        const result = await this.session.track(this.device.transferOut(this.session.endpoints.out, data.bytes));
        if (this.closed) return;
        requireWire(result.status === 'ok' && result.bytesWritten === data.bytes.length,
          'Incomplete bulk OUT (' + result.status + ', ' + result.bytesWritten + ' bytes)');
      } finally { this.writing = false; }
    }
    this.session.checkLease();
    this.worker.postMessage({type: 'completion', id: data.id, bytes}, bytes ? [bytes.buffer] : []);
  }

  async identify(rateProfile) { Object.assign(this, await this.call('identify', this.depth, rateProfile)); }
  async start(index, display, measureTransitions = false, referencePatterns) {
    this.measurement = {started: performance.now(), wireBytes: 0n, peakReads: this.reads, lengths: Array(33 - Math.clz32(this.transferBytes)).fill(0)};
    this.appliedTiming = await this.call('start', index, display, measureTransitions, referencePatterns);
  }
  async carrier() { return this.call('carrier'); }
  async status() {
    const sent = performance.now();
    const status = await this.call('status');
    this.statusLatencyMs = performance.now() - sent;
    return status;
  }
  async snapshot() { return this.metrics(await this.call('snapshot')); }

  metrics(snapshot) {
    return {...snapshot, elapsedMs: performance.now() - this.measurement.started,
      inLengthBins: [...this.measurement.lengths], wireBytes: this.measurement.wireBytes, readHighWater: this.measurement.peakReads};
  }

  async stop() {
    const sent = performance.now();
    const {snapshot, status, statusLatencyMs} = await this.call('stop');
    this.stopLatencyMs = performance.now() - sent;
    this.statusLatencyMs = statusLatencyMs;
    this.finalStatus = status;
    return this.metrics(snapshot);
  }

  invalidate(error) {
    this.closed = true;
    this.worker.terminate();
    for (const pending of this.calls.values()) pending.reject(error);
  }

  fail(error) {
    if (this.closed) return;
    this.invalidate(error);
    this.interrupted(error);
  }

  close() {
    if (!this.closed) this.invalidate(new Error('USB session closed'));
    return this.session.close();
  }
}
