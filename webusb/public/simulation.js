// A deterministic 8-bit counter, independent of browser timer jitter.
export class Simulation {
  identity = 'Simulated GPIO';
  configurations = ['GPIO · 8 bit · counter'];
  index = 0;

  start(_selection, onBlock) {
    this.stop();
    this.index = 0;
    const tick = () => {
      const words = Uint8Array.from({length: 32}, () => this.index++ & 255);
      onBlock({words, items: words.length});
    };
    tick();
    this.timer = setInterval(tick, 100);
  }

  stop() { clearInterval(this.timer); }
  close() { this.stop(); }
}
