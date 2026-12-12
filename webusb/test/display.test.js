import test from 'node:test';
import assert from 'node:assert/strict';
import { Waveform } from '../public/waveform.js';

test('waveform retains the latest samples in logical order after wrap', () => {
  const plot = new Waveform(3);
  plot.append([1, 2]);
  plot.append([3, 4, 5, 6]);
  assert.equal(plot.count, 3);
  assert.deepEqual([0, 1, 2].map(i => plot.at(i)), [4, 5, 6]);
});
