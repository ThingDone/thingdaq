import { Waveform } from './waveform.js';

// A deterministic 8-bit counter, independent of browser timer jitter.
export class Simulation {
  identity = 'Simulated GPIO';
  configurations = ['GPIO · 8 bit · counter'];

  start(_selection, display) {
    clearInterval(this.timer);
    this.items = 0n;
    this.waveform = display ? new Waveform() : null;
    let counter = 0;
    const tick = () => {
      if (this.waveform) this.waveform.append(Uint8Array.from({length: 32}, () => counter++ & 255));
      this.items += 32n;
    };
    tick();
    this.timer = setInterval(tick, 100);
  }

  snapshot() {
    return {items: this.items, loss: 0n, errors: 0, sequences: 0n, words: this.waveform?.snapshot()};
  }

  stop() { clearInterval(this.timer); return this.snapshot(); }
  close() { clearInterval(this.timer); }
}
