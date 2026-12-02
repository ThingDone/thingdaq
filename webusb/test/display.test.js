import test from 'node:test';
import assert from 'node:assert/strict';
import { Waveform } from '../public/waveform.js';
import { Simulation } from '../public/simulation.js';

test('waveform retains the latest samples in logical order after wrap', () => {
  const plot = new Waveform(3);
  plot.append([1, 2]);
  plot.append([3, 4, 5, 6]);
  assert.equal(plot.count, 3);
  assert.deepEqual([0, 1, 2].map(i => plot.at(i)), [4, 5, 6]);
});

test('simulation restarts at the same first sample without USB', () => {
  const sim = new Simulation();
  const blocks = [];
  for (let i = 0; i < 2; i++) {
    sim.start(0, block => blocks.push(block.words));
    sim.stop();
  }
  assert.deepEqual(blocks[0], blocks[1]);
  assert.deepEqual([...blocks[0]], Array.from({length: 32}, (_, i) => i));
});
