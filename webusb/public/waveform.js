const historySize = 128;

export class Waveform {
  constructor(capacity = historySize) {
    this.words = new Uint16Array(capacity);
    this.count = 0;
    this.next = 0;
  }

  append(words) {
    // A block can be much larger than the entire display history.
    for (let i = Math.max(0, words.length - this.words.length); i < words.length; i++) {
      this.words[this.next] = words[i];
      this.next = (this.next + 1) % this.words.length;
    }
    this.count = Math.min(this.words.length, this.count + words.length);
  }

  at(index) {
    return this.words[(this.next + this.words.length - this.count + index) % this.words.length];
  }

  snapshot() {
    return Uint16Array.from({length: this.count}, (_, i) => this.at(i));
  }
}

export function drawWaveform(canvas, words = []) {
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const step = (canvas.width - 48) / historySize;
  ctx.font = '16px monospace';
  ctx.strokeStyle = ctx.fillStyle = '#7fe1c2';
  for (let bit = 0; bit < 4; bit++) {
    const low = 34 + bit * 40;
    ctx.fillText('D' + bit, 8, low);
    ctx.beginPath();
    for (let i = 0; i < words.length; i++) {
      const y = low - 20 * ((words[i] >> bit) & 1);
      if (i === 0) ctx.moveTo(44, y);
      else ctx.lineTo(44 + step * i, y);
      ctx.lineTo(44 + step * (i + 1), y);
    }
    ctx.stroke();
  }
}
