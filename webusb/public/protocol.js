import * as v from './generated-v3.js';

export function requireWire(condition, message) {
  if (!condition) throw new Error(message);
}

export const hex = bytes => Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
export const unhex = raw => Uint8Array.from(raw.match(/../g), pair => parseInt(pair, 16));
export const exactJSON = (value, space) => JSON.stringify(value, (_, x) => typeof x === 'bigint' ? x.toString() : x, space);
const view = bytes => new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
const readers = {u8: 'getUint8', u16: 'getUint16', u32: 'getUint32', u64: 'getBigUint64'};
const writers = {u8: 'setUint8', u16: 'setUint16', u32: 'setUint32', u64: 'setBigUint64'};

export function record(layout, bytes) {
  const {size, fields} = v.layouts[layout];
  requireWire(bytes.length >= size, 'Truncated ' + layout);
  const data = view(bytes);
  const result = {};
  for (const [name, [type, offset, width]] of Object.entries(fields)) {
    if (readers[type]) result[name] = data[readers[type]](offset, true);
    else {
      const field = bytes.subarray(offset, offset + width);
      if (type === 'nul_ascii') {
        const end = field.indexOf(0);
        requireWire(end > 0 && field.subarray(end).every(b => b === 0) &&
          field.subarray(0, end).every(b => b >= 32 && b < 127), 'Invalid ASCII ' + name);
        result[name] = String.fromCharCode(...field.subarray(0, end));
      } else result[name] = field;
    }
    if (name.startsWith('reserved')) requireWire(result[name] === 0, 'Nonzero ' + layout + ' ' + name);
  }
  return result;
}

export function adler32(bytes) {
  let a = 1, b = 0;
  for (const byte of bytes) {
    a = (a + byte) % 65521;
    b = (a + b) % 65521;
  }
  return (b * 65536 + a) >>> 0;
}

export function writeFields(bytes, layout, base, fields) {
  const data = view(bytes);
  for (const [name, value] of Object.entries(fields)) {
    const [type, offset] = v.layouts[layout].fields[name];
    if (writers[type]) data[writers[type]](base + offset, value, true);
    else bytes.set(value, base + offset);
  }
}

export function sealFrame(bytes) {
  view(bytes).setUint32(bytes.length - 4, adler32(bytes.subarray(0, -4)), true);
  return bytes;
}

function ratePage(kind, length) {
  const layout = v.frames[kind]?.pageLayout;
  return layout && length === v.layouts[layout].size;
}

export function command(kind, requestId, payload = new Uint8Array()) {
  if (kind === v.CommandKind.CONFIGURE) requireWire(payload[v.layouts.settings.fields.gpio_width_bits[1]] !== 4,
    'Packed GPIO4 is unsupported in WebUSB');
  const spec = v.frames[kind];
  requireWire(spec?.type === 'request' && (payload.length === v.layouts[spec.layout].size ||
    (ratePage(kind, payload.length) && payload[0] < v.RateProfile.GPIO8_INDEX_12MHZ && Object.values(v.RateProfile).includes(payload[0]))) &&
    Number.isInteger(requestId) && requestId > 0 && requestId <= 0xffffffff, 'Invalid v3 command');
  const bytes = new Uint8Array(v.limits.min_frame_bytes + payload.length);
  writeFields(bytes, 'header', 0, {
    magic: v.magic, version: v.version, kind, header_length: v.layouts.header.size,
    checksum_algorithm: v.ChecksumAlgorithm.ADLER32, total_length: bytes.length,
    payload_length: payload.length, request_id: requestId,
  });
  bytes.set(payload, v.layouts.header.size);
  return sealFrame(bytes);
}

// A timing vector is not an advertisement. Only negotiated pages reach capture.
export function gpioSpan(page, hz, unit, period, first, count) {
  requireWire([page, hz, unit, period, count].every(Number.isInteger) &&
    typeof first === 'bigint' && count > 0 && count <= 0xffffffff &&
    v.GPIO_TIMINGS.some(raw => {
      const row = unhex(raw);
      return row[0] === page && row[1] === unit && row[2] === period &&
        view(row).getUint32(3, true) === hz;
    }), 'Unknown GPIO timing');
  const step = unit === v.extensionPlan.unit_sample_index ? 1n : BigInt(period);
  const end = first + BigInt(count) * step;
  requireWire(first >= 0n && first % step === 0n && end < (1n << 64n), 'Invalid GPIO span');
  return {end, duration: [BigInt(count), BigInt(hz)]};
}

function checkHeader(h, gpioPeriod) {
  const f = v.frames[h.kind];
  requireWire(h.magic === v.magic && h.version === v.version && h.header_length === v.layouts.header.size &&
    h.checksum_algorithm === v.ChecksumAlgorithm.ADLER32 && f &&
    !(h.flags & ~f.flags) && h.total_length === h.payload_length + v.limits.min_frame_bytes, 'Invalid v3 header');
  if (f.type === 'data') {
    const period = BigInt(h.kind === v.FrameKind.ADC_DATA ? v.timing.adc_pair_period_ticks : gpioPeriod);
    requireWire(h.total_length <= v.limits.max_data_frame_bytes && h.payload_length > v.limits.data_prefix_bytes &&
      h.run_id && !h.request_id && h.item_count > 0 &&
      h.item_count <= (h.kind === v.FrameKind.ADC_DATA ? v.limits.max_adc_pairs : v.limits.max_gpio8_samples) &&
      h.first_sample_ticks % period === 0n && h.first_sample_ticks + BigInt(h.item_count) * period < (1n << 64n) &&
      (!(h.flags & v.FrameFlag.OVERRUN_BEFORE) || (h.flags & v.FrameFlag.GAP_BEFORE)), 'Invalid data header');
  } else {
    const failed = Boolean(h.flags & v.FrameFlag.RESPONSE_ERROR);
    const layout = failed && f.type === 'response' ? 'response_prefix' : f.layout;
    requireWire(!h.sequence && !h.first_sample_ticks && !h.item_count && (h.request_id || failed) &&
      (f.type !== 'request' || !h.run_id) && (f.type !== 'error_response' || failed) &&
      (h.kind !== v.FrameKind.START_RESPONSE || failed || h.run_id) &&
      (h.payload_length === v.layouts[layout].size || ratePage(h.kind, h.payload_length)) && h.total_length <= v.limits.max_control_frame_bytes,
      'Invalid control header');
  }
}

export function decodeSamples(h, payload, gpioPeriod = v.timing.gpio_sample_period_ticks) {
  const {encoding, item_bytes: width, decoded_bytes: size, run_count: runs} = record('data_prefix', payload);
  const adc = h.kind === v.FrameKind.ADC_DATA;
  const count = h.item_count;
  const data = payload.subarray(v.layouts.data_prefix.size);
  const d = view(data);
  requireWire((adc ? width === 4 : width === 1 || width === 2) &&
    count > 0 && size === count * width && size <= v.limits.max_logical_payload_bytes, 'Invalid decoded sample size');
  let samples;
  if (encoding === v.Encoding.RAW) {
    requireWire(!runs && data.length === size, 'Invalid RAW length');
    samples = width === 1 ? data : Uint16Array.from({length: size / 2}, (_, i) => d.getUint16(i * 2, true));
    requireWire(!adc || samples.every(code => code < 4096), 'Invalid RAW ADC code');
  } else if (encoding === v.Encoding.ADC_PACK12 && adc) {
    requireWire(!runs && data.length === 3 * count, 'Invalid PACK12 length');
    samples = new Uint16Array(count * 2);
    for (let i = 0; i < count; i++) {
      const mid = data[i * 3 + 1];
      samples[i * 2] = data[i * 3] | ((mid & 15) << 8);
      samples[i * 2 + 1] = (mid >> 4) | (data[i * 3 + 2] << 4);
    }
  } else if (encoding === v.Encoding.GPIO_RLE && !adc) {
    requireWire(runs > 0 && runs <= count && data.length === runs * (2 + width) && data.length < size,
      'Invalid GPIO RLE length');
    let total = 0, previous = -1;
    for (let i = 0; i < data.length; i += 2 + width) {
      const length = d.getUint16(i, true);
      const value = width === 1 ? data[i + 2] : d.getUint16(i + 2, true);
      requireWire(length && total + length <= count && value !== previous, 'Invalid GPIO RLE run');
      total += length;
      previous = value;
    }
    requireWire(total === count, 'Incomplete GPIO RLE coverage');
    samples = width === 1 ? new Uint8Array(count) : new Uint16Array(count);
    let start = 0;
    for (let i = 0; i < data.length; i += 2 + width) {
      const end = start + d.getUint16(i, true);
      samples.fill(width === 1 ? data[i + 2] : d.getUint16(i + 2, true), start, end);
      start = end;
    }
  } else throw new Error('Unsupported sample encoding ' + encoding);
  const period = adc ? v.timing.adc_pair_period_ticks : gpioPeriod;
  return {samples, encoding, width, adc, firstIndex: h.first_sample_ticks / BigInt(period)};
}

export class FrameParser {
  gpioPeriod = v.timing.gpio_sample_period_ticks;
  buffer = new Uint8Array(Math.max(v.limits.max_data_frame_bytes, v.limits.max_control_frame_bytes));
  length = 0;
  errors = 0;
  checksumErrors = 0;
  discardedBytes = 0n;

  push(input, onFrame, onError = () => {}) {
    for (let offset = 0; offset < input.length;) {
      const take = Math.min(input.length - offset, this.buffer.length - this.length);
      this.buffer.set(input.subarray(offset, offset + take), this.length);
      offset += take;
      this.length += take;
      let pos = 0;
      const data = view(this.buffer);
      while (this.length - pos >= 4) {
        if (data.getUint32(pos, true) !== v.magic) { pos++; this.discardedBytes++; continue; }
        if (this.length - pos < v.layouts.header.size) break;
        let frame, h, verified = false;
        try {
          h = record('header', this.buffer.subarray(pos));
          checkHeader(h, this.gpioPeriod);
          if (this.length - pos < h.total_length) break;
          const end = pos + h.total_length;
          if (adler32(this.buffer.subarray(pos, end - 4)) !== data.getUint32(end - 4, true)) {
            this.checksumErrors++;
            throw new Error('Frame checksum mismatch');
          }
          verified = true;
          const payload = this.buffer.slice(pos + h.header_length, end - 4);
          const spec = v.frames[h.kind];
          if (spec.type === 'data') frame = {header: h, data: decodeSamples(h, payload, this.gpioPeriod)};
          else {
            const failed = Boolean(h.flags & v.FrameFlag.RESPONSE_ERROR);
            const page = ratePage(h.kind, payload.length);
            const layout = page ? spec.pageLayout : failed && spec.type === 'response' ? 'response_prefix' : spec.layout;
            const fields = record(layout, payload);
            if (page) requireWire(Object.values(v.RateProfile).includes(fields.rate_profile), 'Unknown rate page');
            if (spec.type !== 'request') {
              requireWire(fields.response_status === (failed ? v.ResponseStatus.ERROR : v.ResponseStatus.OK) &&
                (failed ? fields.error_code !== 0 : fields.error_code === 0), 'Invalid response prefix');
            }
            frame = {header: h, fields};
          }
        } catch (error) {
          this.errors++;
          const skip = verified ? h.total_length : 1;
          pos += skip;
          this.discardedBytes += BigInt(skip);
          onError(error);
          continue;
        }
        pos += h.total_length;
        onFrame(frame);
      }
      this.buffer.copyWithin(0, pos, this.length);
      this.length -= pos;
    }
  }
}
