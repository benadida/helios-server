/**
 * Elliptic-Curve Exponential ElGamal for Helios (NIST P-384 and P-521).
 *
 * Implements the exact specification in docs/ec-elgamal-spec.md and is
 * byte-for-byte compatible with helios/crypto/ec.py.
 */

import { p384 } from '@noble/curves/p384';
import { p521 } from '@noble/curves/p521';
import { sha256, sha384, sha512 } from '@noble/hashes/sha2';

export type CurveName = 'P-384' | 'P-521';

export const DOMAIN_CHOICE_PROOF = 'helios-ec-2026:choice-proof:v1';
export const DOMAIN_OVERALL_PROOF = 'helios-ec-2026:overall-proof:v1';
export const DOMAIN_DECRYPTION_PROOF = 'helios-ec-2026:decryption-proof:v1';
export const DOMAIN_KEY_PROOF = 'helios-ec-2026:key-proof:v1';

interface NoblePoint {
  add(other: NoblePoint): NoblePoint;
  negate(): NoblePoint;
  multiply(scalar: bigint): NoblePoint;
  equals(other: NoblePoint): boolean;
  toAffine(): { x: bigint; y: bigint };
  assertValidity(): void;
}

interface NoblePointCtor {
  BASE: NoblePoint;
  ZERO: NoblePoint;
  fromAffine(p: { x: bigint; y: bigint }): NoblePoint;
}

export interface CurveSpec {
  name: CurveName;
  datatypePrefix: string;
  coordLen: number;
  pointByteLen: number;
  pointB64Len: number;
  scalarB64Len: number;
  p: bigint;
  a: bigint;
  b: bigint;
  n: bigint;
  nBitLength: number;
  hashFn: (data: Uint8Array) => Uint8Array;
  Point: NoblePointCtor;
}

function b64urlLen(byteLen: number): number {
  const q = Math.floor(byteLen / 3);
  const r = byteLen % 3;
  return 4 * q + (r === 0 ? 0 : r + 1);
}

export const CURVES: Record<CurveName, CurveSpec> = {
  'P-384': {
    name: 'P-384',
    datatypePrefix: '2026/p384',
    coordLen: 48,
    pointByteLen: 49,
    pointB64Len: b64urlLen(49),
    scalarB64Len: b64urlLen(48),
    p: 0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeffffffff0000000000000000ffffffffn,
    a: 0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeffffffff0000000000000000fffffffcn,
    b: 0xb3312fa7e23ee7e4988e056be3f82d19181d9c6efe8141120314088f5013875ac656398d8a2ed19d2a85c8edd3ec2aefn,
    n: 0xffffffffffffffffffffffffffffffffffffffffffffffffc7634d81f4372ddf581a0db248b0a77aecec196accc52973n,
    nBitLength: 384,
    hashFn: sha384,
    Point: p384.ProjectivePoint as unknown as NoblePointCtor,
  },
  'P-521': {
    name: 'P-521',
    datatypePrefix: '2026/p521',
    coordLen: 66,
    pointByteLen: 67,
    pointB64Len: b64urlLen(67),
    scalarB64Len: b64urlLen(66),
    p: 0x01ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffn,
    a: 0x01fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffcn,
    b: 0x0051953eb9618e1c9a1f929a21a0b68540eea2da725b99b315f3b8b489918ef109e156193951ec7e937b1652c0bd3bb1bf073573df883d2c34f1ef451fd46b503f00n,
    n: 0x01fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffa51868783bf2f966b7fcc0148f709a5d03bb5c9b8899c47aebb6fb71e91386409n,
    nBitLength: 521,
    hashFn: sha512,
    Point: p521.ProjectivePoint as unknown as NoblePointCtor,
  },
};

export function getCurve(name: string): CurveSpec {
  if (name === 'P-384' || name === 'P-521') {
    return CURVES[name];
  }
  throw new Error(`Unsupported curve: ${String(name)}`);
}

// --- Base64 & Base64url ---

const B64_STD_CHARS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
const B64URL_CHARS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_';
const B64URL_RE = /^[A-Za-z0-9_-]+$/;
const B64URL_LUT = new Int8Array(128).fill(-1);
for (let i = 0; i < B64URL_CHARS.length; i++) {
  B64URL_LUT[B64URL_CHARS.charCodeAt(i)] = i;
}

export function b64StdEncode(bytes: Uint8Array): string {
  let out = '';
  const len = bytes.length;
  for (let i = 0; i < len; i += 3) {
    const b0 = bytes[i];
    const b1 = i + 1 < len ? bytes[i + 1] : 0;
    const b2 = i + 2 < len ? bytes[i + 2] : 0;
    out += B64_STD_CHARS[b0 >> 2];
    out += B64_STD_CHARS[((b0 & 3) << 4) | (b1 >> 4)];
    out += i + 1 < len ? B64_STD_CHARS[((b1 & 15) << 2) | (b2 >> 6)] : '=';
    out += i + 2 < len ? B64_STD_CHARS[b2 & 63] : '=';
  }
  return out;
}

export function b64urlEncode(bytes: Uint8Array): string {
  let out = '';
  const len = bytes.length;
  for (let i = 0; i < len; i += 3) {
    const b0 = bytes[i];
    const b1 = i + 1 < len ? bytes[i + 1] : 0;
    const b2 = i + 2 < len ? bytes[i + 2] : 0;
    out += B64URL_CHARS[b0 >> 2];
    out += B64URL_CHARS[((b0 & 3) << 4) | (b1 >> 4)];
    if (i + 1 < len) out += B64URL_CHARS[((b1 & 15) << 2) | (b2 >> 6)];
    if (i + 2 < len) out += B64URL_CHARS[b2 & 63];
  }
  return out;
}

export function b64urlDecode(s: string, expectedByteLen: number): Uint8Array {
  if (typeof s !== 'string') {
    throw new Error('Expected base64url string');
  }
  const expectedStrLen = b64urlLen(expectedByteLen);
  if (s.length !== expectedStrLen) {
    throw new Error(`Invalid base64url length ${s.length} (expected ${expectedStrLen})`);
  }
  if (!B64URL_RE.test(s)) {
    throw new Error('Non-canonical base64url characters');
  }

  const out = new Uint8Array(expectedByteLen);
  let outIdx = 0;
  for (let i = 0; i < s.length; i += 4) {
    const c0 = B64URL_LUT[s.charCodeAt(i)];
    const c1 = B64URL_LUT[s.charCodeAt(i + 1)];
    const c2 = i + 2 < s.length ? B64URL_LUT[s.charCodeAt(i + 2)] : 0;
    const c3 = i + 3 < s.length ? B64URL_LUT[s.charCodeAt(i + 3)] : 0;
    if (c0 < 0 || c1 < 0 || c2 < 0 || c3 < 0) {
      throw new Error('Invalid base64url character');
    }
    if (outIdx < expectedByteLen) out[outIdx++] = (c0 << 2) | (c1 >> 4);
    if (i + 2 < s.length && outIdx < expectedByteLen) out[outIdx++] = ((c1 & 15) << 4) | (c2 >> 2);
    if (i + 3 < s.length && outIdx < expectedByteLen) out[outIdx++] = ((c2 & 3) << 6) | c3;
  }

  if (b64urlEncode(out) !== s) {
    throw new Error('Non-canonical base64url encoding (trailing bits set)');
  }
  return out;
}

const utf8Encoder = new TextEncoder();

export function hashB64(s: string): string {
  const digest = sha256(utf8Encoder.encode(s));
  const b64 = b64StdEncode(digest);
  // Matches Python helios.crypto.utils.hash_b64: removes trailing '='
  return b64.slice(0, -1);
}

/**
 * Escape a string identically to Python's json.dumps(..., ensure_ascii=True).
 */
function pythonQuoteString(s: string): string {
  return JSON.stringify(s).replace(/[\u007f-\uffff]/g, (ch) => {
    return '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0');
  });
}

/**
 * Deterministic JSON matching Python's json.dumps(d, sort_keys=True)
 * (sorted keys, ": " and ", " separators, ASCII-escaped strings).
 */
export function pythonToJSON(val: unknown): string {
  if (val === null || val === undefined) return 'null';
  if (typeof val === 'boolean' || typeof val === 'number') return String(val);
  if (typeof val === 'string') return pythonQuoteString(val);
  if (typeof val === 'object' && typeof (val as { toJSONObject?: () => unknown }).toJSONObject === 'function') {
    return pythonToJSON((val as { toJSONObject: () => unknown }).toJSONObject());
  }
  if (Array.isArray(val)) {
    return '[' + val.map((el) => pythonToJSON(el)).join(', ') + ']';
  }
  const obj = val as Record<string, unknown>;
  const keys = Object.keys(obj).sort();
  return '{' + keys.map((k) => pythonQuoteString(k) + ': ' + pythonToJSON(obj[k])).join(', ') + '}';
}

/**
 * Deterministic compact JSON matching Python's json.dumps(d, sort_keys=True, separators=(',', ':'))
 * and JS JSON.stringify on sorted-key objects.
 */
export function compactSortedJSON(val: unknown): string {
  if (val === null || val === undefined) return 'null';
  if (typeof val === 'boolean' || typeof val === 'number') return String(val);
  if (typeof val === 'string') return JSON.stringify(val);
  if (typeof val === 'object' && typeof (val as { toJSONObject?: () => unknown }).toJSONObject === 'function') {
    return compactSortedJSON((val as { toJSONObject: () => unknown }).toJSONObject());
  }
  if (Array.isArray(val)) {
    return '[' + val.map((el) => compactSortedJSON(el)).join(',') + ']';
  }
  const obj = val as Record<string, unknown>;
  const keys = Object.keys(obj).sort();
  return '{' + keys.map((k) => JSON.stringify(k) + ':' + compactSortedJSON(obj[k])).join(',') + '}';
}

// --- BigInt <-> big-endian bytes & modular arithmetic ---

export function bytesToBigInt(bytes: Uint8Array): bigint {
  let result = 0n;
  for (let i = 0; i < bytes.length; i++) {
    result = (result << 8n) | BigInt(bytes[i]);
  }
  return result;
}

export function bigIntToBytes(value: bigint, length: number): Uint8Array {
  if (value < 0n) throw new Error('Expected non-negative bigint');
  const out = new Uint8Array(length);
  let v = value;
  for (let i = length - 1; i >= 0; i--) {
    out[i] = Number(v & 0xffn);
    v >>= 8n;
  }
  if (v !== 0n) throw new Error('BigInt overflows byte length');
  return out;
}

function mod(a: bigint, m: bigint): bigint {
  const r = a % m;
  return r >= 0n ? r : r + m;
}

function modPow(base: bigint, exp: bigint, m: bigint): bigint {
  let result = 1n;
  let b = mod(base, m);
  let e = exp;
  while (e > 0n) {
    if ((e & 1n) === 1n) {
      result = (result * b) % m;
    }
    b = (b * b) % m;
    e >>= 1n;
  }
  return result;
}

// --- Scalars & uniform randomness ---

export function encodeScalar(curve: CurveName, value: bigint): string {
  const spec = getCurve(curve);
  if (typeof value !== 'bigint' || value < 0n || value >= spec.n) {
    throw new Error('Scalar out of range [0, n)');
  }
  return b64urlEncode(bigIntToBytes(value, spec.coordLen));
}

export function decodeScalar(curve: CurveName, s: string): bigint {
  const spec = getCurve(curve);
  const raw = b64urlDecode(s, spec.coordLen);
  const val = bytesToBigInt(raw);
  if (val < 0n || val >= spec.n) {
    throw new Error('Scalar out of range [0, n)');
  }
  return val;
}

function randomBelow(maximum: bigint): bigint {
  if (maximum <= 0n) throw new Error('maximum must be positive');
  const bitLen = maximum.toString(2).length;
  const byteLen = Math.ceil(bitLen / 8);
  const excessBits = byteLen * 8 - bitLen;
  const topMask = 0xff >>> excessBits;
  const buf = new Uint8Array(byteLen);
  const cryptoObj = globalThis.crypto;
  if (!cryptoObj || typeof cryptoObj.getRandomValues !== 'function') {
    throw new Error('crypto.getRandomValues is unavailable');
  }
  while (true) {
    cryptoObj.getRandomValues(buf);
    buf[0] &= topMask;
    const candidate = bytesToBigInt(buf);
    if (candidate < maximum) {
      return candidate;
    }
  }
}

export function randomScalar(curve: CurveName): bigint {
  return randomBelow(getCurve(curve).n);
}

export function randomNonZeroScalar(curve: CurveName): bigint {
  return 1n + randomBelow(getCurve(curve).n - 1n);
}

export class ECScalar {
  readonly curve: CurveName;
  readonly value: bigint;

  constructor(curve: CurveName, value: bigint) {
    const spec = getCurve(curve);
    if (typeof value !== 'bigint' || value < 0n || value >= spec.n) {
      throw new Error('Scalar out of range [0, n)');
    }
    this.curve = curve;
    this.value = value;
  }

  encode(): string {
    return encodeScalar(this.curve, this.value);
  }

  toJSONObject(): string {
    return this.encode();
  }

  static decode(curve: CurveName, s: string): ECScalar {
    return new ECScalar(curve, decodeScalar(curve, s));
  }
}

// --- Points ---

export class ECPoint {
  readonly curve: CurveName;
  readonly isIdentity: boolean;
  private readonly _point: NoblePoint;
  private readonly _x: bigint | null;
  private readonly _y: bigint | null;

  constructor(curve: CurveName, point: NoblePoint, isIdentity: boolean, x?: bigint, y?: bigint) {
    this.curve = curve;
    this._point = point;
    this.isIdentity = isIdentity;
    if (isIdentity) {
      this._x = null;
      this._y = null;
    } else if (x !== undefined && y !== undefined) {
      this._x = x;
      this._y = y;
    } else {
      const aff = point.toAffine();
      this._x = aff.x;
      this._y = aff.y;
    }
  }

  static identity(curve: CurveName): ECPoint {
    return IDENTITY_POINTS[getCurve(curve).name];
  }

  static generator(curve: CurveName): ECPoint {
    return GENERATOR_POINTS[getCurve(curve).name];
  }

  static fromBytes(curve: CurveName, raw: Uint8Array): ECPoint {
    const spec = getCurve(curve);
    if (!(raw instanceof Uint8Array)) {
      throw new Error('Expected Uint8Array');
    }
    if (raw.length === 1 && raw[0] === 0x00) {
      return ECPoint.identity(spec.name);
    }
    if (raw.length !== spec.pointByteLen) {
      throw new Error(`Invalid point byte length ${raw.length} for ${curve}`);
    }
    const prefix = raw[0];
    if (prefix !== 0x02 && prefix !== 0x03) {
      throw new Error(`Invalid compressed point prefix 0x${prefix.toString(16)}`);
    }
    const x = bytesToBigInt(raw.subarray(1));
    if (x < 0n || x >= spec.p) {
      throw new Error('Point x coordinate not below field prime p');
    }
    // y^2 = x^3 - 3x + b (mod p), and p === 3 (mod 4) for both P-384 and P-521
    const x3 = (mod(x * x, spec.p) * x) % spec.p;
    const rhs = mod(x3 - 3n * x + spec.b, spec.p);
    let y = modPow(rhs, (spec.p + 1n) >> 2n, spec.p);
    if ((y * y) % spec.p !== rhs || y === 0n) {
      throw new Error(`Point is not on curve ${curve}`);
    }
    if ((y & 1n) !== BigInt(prefix & 1)) {
      y = spec.p - y;
    }
    const pt = spec.Point.fromAffine({ x, y });
    pt.assertValidity();
    return new ECPoint(spec.name, pt, false, x, y);
  }

  static decode(curve: CurveName, s: string): ECPoint {
    const spec = getCurve(curve);
    if (typeof s !== 'string') {
      throw new Error('Expected base64url string for point');
    }
    if (s === 'AA') {
      return ECPoint.identity(spec.name);
    }
    const raw = b64urlDecode(s, spec.pointByteLen);
    return ECPoint.fromBytes(spec.name, raw);
  }

  toBytes(): Uint8Array {
    if (this.isIdentity) {
      return new Uint8Array([0x00]);
    }
    const spec = CURVES[this.curve];
    const out = new Uint8Array(spec.pointByteLen);
    out[0] = 0x02 | Number(this._y! & 1n);
    out.set(bigIntToBytes(this._x!, spec.coordLen), 1);
    return out;
  }

  encode(): string {
    if (this.isIdentity) return 'AA';
    return b64urlEncode(this.toBytes());
  }

  toJSONObject(): string {
    return this.encode();
  }

  add(other: ECPoint): ECPoint {
    if (this.curve !== other.curve) {
      throw new Error(`Cannot add points on different curves: ${this.curve} vs ${other.curve}`);
    }
    if (this.isIdentity) return other;
    if (other.isIdentity) return this;
    const sum = this._point.add(other._point);
    const spec = CURVES[this.curve];
    if (sum.equals(spec.Point.ZERO)) {
      return ECPoint.identity(this.curve);
    }
    return new ECPoint(this.curve, sum, false);
  }

  negate(): ECPoint {
    if (this.isIdentity) return this;
    const spec = CURVES[this.curve];
    return new ECPoint(this.curve, this._point.negate(), false, this._x!, spec.p - this._y!);
  }

  sub(other: ECPoint): ECPoint {
    if (this.curve !== other.curve) {
      throw new Error(`Cannot subtract points on different curves: ${this.curve} vs ${other.curve}`);
    }
    if (other.isIdentity) return this;
    if (this.isIdentity) return other.negate();
    return this.add(other.negate());
  }

  mul(scalar: bigint | number): ECPoint {
    let s: bigint;
    if (typeof scalar === 'number') {
      if (!Number.isSafeInteger(scalar)) {
        throw new Error(`Expected safe integer scalar, got ${String(scalar)}`);
      }
      s = BigInt(scalar);
    } else {
      s = scalar;
    }
    const spec = CURVES[this.curve];
    const k = mod(s, spec.n);
    if (k === 0n || this.isIdentity) {
      return ECPoint.identity(this.curve);
    }
    return new ECPoint(this.curve, this._point.multiply(k), false);
  }

  equals(other: ECPoint | null | undefined): boolean {
    if (!(other instanceof ECPoint)) return false;
    if (this.curve !== other.curve || this.isIdentity !== other.isIdentity) return false;
    if (this.isIdentity) return true;
    return this._x === other._x && this._y === other._y;
  }
}

const IDENTITY_POINTS: Record<CurveName, ECPoint> = {
  'P-384': new ECPoint('P-384', CURVES['P-384'].Point.ZERO, true),
  'P-521': new ECPoint('P-521', CURVES['P-521'].Point.ZERO, true),
};

const GENERATOR_POINTS: Record<CurveName, ECPoint> = {
  'P-384': new ECPoint('P-384', CURVES['P-384'].Point.BASE, false),
  'P-521': new ECPoint('P-521', CURVES['P-521'].Point.BASE, false),
};

// --- Transcripts ---

export class Transcript {
  private readonly chunks: Uint8Array[] = [];
  private totalLen = 0;

  appendBytes(data: Uint8Array): void {
    const frame = new Uint8Array(4 + data.length);
    const view = new DataView(frame.buffer);
    view.setUint32(0, data.length, false);
    frame.set(data, 4);
    this.chunks.push(frame);
    this.totalLen += frame.length;
  }

  appendStr(s: string): void {
    if (typeof s !== 'string') throw new Error('Expected string for transcript frame');
    this.appendBytes(utf8Encoder.encode(s));
  }

  appendUint32(v: number): void {
    if (!Number.isInteger(v) || v < 0 || v > 0xffffffff) {
      throw new Error(`Expected uint32, got ${String(v)}`);
    }
    const buf = new Uint8Array(4);
    new DataView(buf.buffer).setUint32(0, v, false);
    this.appendBytes(buf);
  }

  appendPoint(pt: ECPoint): void {
    this.appendBytes(pt.toBytes());
  }

  toBytes(): Uint8Array {
    const out = new Uint8Array(this.totalLen);
    let offset = 0;
    for (const chunk of this.chunks) {
      out.set(chunk, offset);
      offset += chunk.length;
    }
    return out;
  }

  challenge(curve: CurveName): bigint {
    const spec = getCurve(curve);
    const digest = spec.hashFn(this.toBytes());
    return bytesToBigInt(digest) % spec.n;
  }
}

export function buildChoiceProofTranscript(
  curve: CurveName,
  electionHash: string,
  questionIndex: number,
  answerIndex: number,
  pkY: ECPoint,
  alpha: ECPoint,
  beta: ECPoint,
  plaintexts: number[],
  commitments: Array<[ECPoint, ECPoint]>
): Transcript {
  const t = new Transcript();
  t.appendStr(DOMAIN_CHOICE_PROOF);
  t.appendStr(curve);
  t.appendStr(electionHash);
  t.appendUint32(questionIndex);
  t.appendUint32(answerIndex);
  t.appendPoint(pkY);
  t.appendPoint(alpha);
  t.appendPoint(beta);
  t.appendUint32(plaintexts.length);
  for (const m of plaintexts) {
    t.appendUint32(m);
  }
  for (const [A, B] of commitments) {
    t.appendPoint(A);
    t.appendPoint(B);
  }
  return t;
}

export function buildOverallProofTranscript(
  curve: CurveName,
  electionHash: string,
  questionIndex: number,
  pkY: ECPoint,
  alpha: ECPoint,
  beta: ECPoint,
  plaintexts: number[],
  commitments: Array<[ECPoint, ECPoint]>
): Transcript {
  const t = new Transcript();
  t.appendStr(DOMAIN_OVERALL_PROOF);
  t.appendStr(curve);
  t.appendStr(electionHash);
  t.appendUint32(questionIndex);
  t.appendPoint(pkY);
  t.appendPoint(alpha);
  t.appendPoint(beta);
  t.appendUint32(plaintexts.length);
  for (const m of plaintexts) {
    t.appendUint32(m);
  }
  for (const [A, B] of commitments) {
    t.appendPoint(A);
    t.appendPoint(B);
  }
  return t;
}

export function buildDecryptionProofTranscript(
  curve: CurveName,
  electionHash: string,
  questionIndex: number,
  answerIndex: number,
  trusteePkY: ECPoint,
  alpha: ECPoint,
  beta: ECPoint,
  decFactor: ECPoint,
  A: ECPoint,
  B: ECPoint
): Transcript {
  const t = new Transcript();
  t.appendStr(DOMAIN_DECRYPTION_PROOF);
  t.appendStr(curve);
  t.appendStr(electionHash);
  t.appendUint32(questionIndex);
  t.appendUint32(answerIndex);
  t.appendPoint(trusteePkY);
  t.appendPoint(alpha);
  t.appendPoint(beta);
  t.appendPoint(decFactor);
  t.appendPoint(A);
  t.appendPoint(B);
  return t;
}

export function buildKeyProofTranscript(
  curve: CurveName,
  electionUuid: string,
  trusteeUuid: string,
  trusteePkY: ECPoint,
  A: ECPoint
): Transcript {
  const t = new Transcript();
  t.appendStr(DOMAIN_KEY_PROOF);
  t.appendStr(curve);
  t.appendStr(electionUuid);
  t.appendStr(trusteeUuid);
  t.appendPoint(trusteePkY);
  t.appendPoint(A);
  return t;
}

function checkProofScalars(curve: CurveName, proof: { commitment: unknown; challenge: bigint; response: bigint }): boolean {
  const spec = getCurve(curve);
  if (typeof proof.commitment !== 'string' || proof.commitment !== '') return false;
  if (typeof proof.challenge !== 'bigint' || typeof proof.response !== 'bigint') return false;
  return proof.challenge >= 0n && proof.challenge < spec.n && proof.response >= 0n && proof.response < spec.n;
}

// --- Proof Objects ---

export class ECZKProof {
  readonly curve: CurveName;
  readonly commitment: string;
  readonly challenge: bigint;
  readonly response: bigint;

  constructor(curve: CurveName, challenge: bigint, response: bigint, commitment = '') {
    getCurve(curve);
    this.curve = curve;
    this.commitment = commitment;
    this.challenge = challenge;
    this.response = response;
  }

  toJSONObject(): { challenge: string; commitment: string; response: string } {
    if (this.commitment !== '') {
      throw new Error('Curve proof commitment must be empty string');
    }
    return {
      challenge: encodeScalar(this.curve, this.challenge),
      commitment: '',
      response: encodeScalar(this.curve, this.response),
    };
  }

  static fromJSONObject(d: unknown, curve: CurveName): ECZKProof {
    if (!d || typeof d !== 'object') throw new Error('Invalid EC proof object');
    const obj = d as Record<string, unknown>;
    if (!('commitment' in obj) || typeof obj.commitment !== 'string' || obj.commitment !== '') {
      throw new Error('Curve proof commitment must be empty string');
    }
    if (typeof obj.challenge !== 'string' || typeof obj.response !== 'string') {
      throw new Error('Missing challenge or response in EC proof');
    }
    const c = decodeScalar(curve, obj.challenge);
    const s = decodeScalar(curve, obj.response);
    return new ECZKProof(curve, c, s, '');
  }
}

export class ECZKDisjunctiveProof {
  readonly curve: CurveName;
  readonly proofs: ECZKProof[];

  constructor(curve: CurveName, proofs: ECZKProof[]) {
    getCurve(curve);
    this.curve = curve;
    this.proofs = proofs;
  }

  toJSONObject(): Array<{ challenge: string; commitment: string; response: string }> {
    return this.proofs.map((p) => p.toJSONObject());
  }

  static fromJSONObject(d: unknown, curve: CurveName): ECZKDisjunctiveProof | null {
    if (d === null || d === undefined) return null;
    if (!Array.isArray(d)) throw new Error('Disjunctive proof must be an array');
    return new ECZKDisjunctiveProof(curve, d.map((p) => ECZKProof.fromJSONObject(p, curve)));
  }
}

export class ECDLogProof {
  readonly curve: CurveName;
  readonly commitment: string;
  readonly challenge: bigint;
  readonly response: bigint;

  constructor(curve: CurveName, challenge: bigint, response: bigint, commitment = '') {
    getCurve(curve);
    this.curve = curve;
    this.commitment = commitment;
    this.challenge = challenge;
    this.response = response;
  }

  toJSONObject(): { challenge: string; commitment: string; response: string } {
    if (this.commitment !== '') {
      throw new Error('Curve key proof commitment must be empty string');
    }
    return {
      challenge: encodeScalar(this.curve, this.challenge),
      commitment: '',
      response: encodeScalar(this.curve, this.response),
    };
  }

  static fromJSONObject(d: unknown, curve: CurveName): ECDLogProof {
    if (!d || typeof d !== 'object') throw new Error('Invalid EC DLogProof object');
    const obj = d as Record<string, unknown>;
    if (!('commitment' in obj) || typeof obj.commitment !== 'string' || obj.commitment !== '') {
      throw new Error('Curve key proof commitment must be empty string');
    }
    if (typeof obj.challenge !== 'string' || typeof obj.response !== 'string') {
      throw new Error('Missing challenge or response in EC DLogProof');
    }
    const c = decodeScalar(curve, obj.challenge);
    const s = decodeScalar(curve, obj.response);
    return new ECDLogProof(curve, c, s, '');
  }
}

// --- Keys & Ciphertext ---

export class ECPublicKey {
  readonly isEC = true;
  readonly curve: CurveName;
  readonly y: ECPoint;

  constructor(curve: CurveName, y: ECPoint) {
    getCurve(curve);
    if (y.curve !== curve) {
      throw new Error(`Public key point curve ${y.curve} does not match ${curve}`);
    }
    this.curve = curve;
    this.y = y;
  }

  validate(): void {
    if (this.y.isIdentity) {
      throw new Error('Public key cannot be the identity point');
    }
  }

  identityCiphertext(): ECCiphertext {
    const O = ECPoint.identity(this.curve);
    return new ECCiphertext(this.curve, O, O, this);
  }

  encryptWithR(m: number, r: bigint): ECCiphertext {
    this.validate();
    const spec = CURVES[this.curve];
    if (typeof r !== 'bigint' || r < 1n || r >= spec.n) {
      throw new Error('Encryption randomness must be in [1, n - 1]');
    }
    const G = ECPoint.generator(this.curve);
    const alpha = G.mul(r);
    const beta = G.mul(BigInt(m)).add(this.y.mul(r));
    return new ECCiphertext(this.curve, alpha, beta, this);
  }

  encryptReturnR(m: number): { ciphertext: ECCiphertext; r: bigint } {
    const r = randomNonZeroScalar(this.curve);
    return { ciphertext: this.encryptWithR(m, r), r };
  }

  multiply(other: ECPublicKey | number): ECPublicKey {
    if (other === 0 || other === 1) return this;
    if (!(other instanceof ECPublicKey)) {
      throw new Error('Incompatible public key');
    }
    if (this.curve !== other.curve) {
      throw new Error(`Incompatible public key curves: ${this.curve} vs ${other.curve}`);
    }
    return new ECPublicKey(this.curve, this.y.add(other.y));
  }

  equals(other: unknown): boolean {
    if (!(other instanceof ECPublicKey)) return false;
    return this.curve === other.curve && this.y.equals(other.y);
  }

  verifyKnowledgeOfSecretKey(proof: ECDLogProof, electionUuid: string, trusteeUuid: string): boolean {
    if (!(proof instanceof ECDLogProof) || proof.curve !== this.curve) return false;
    if (this.y.isIdentity) return false;
    if (!checkProofScalars(this.curve, proof)) return false;
    const G = ECPoint.generator(this.curve);
    const A = G.mul(proof.response).sub(this.y.mul(proof.challenge));
    const expected = buildKeyProofTranscript(this.curve, electionUuid, trusteeUuid, this.y, A).challenge(this.curve);
    return proof.challenge === expected;
  }

  verifyDecryptionFactor(
    ciphertext: ECCiphertext,
    decFactor: ECPoint,
    proof: ECZKProof,
    electionHash: string,
    questionIndex: number,
    answerIndex: number
  ): boolean {
    if (!(proof instanceof ECZKProof) || proof.curve !== this.curve) return false;
    if (this.y.isIdentity) return false;
    if (!(ciphertext instanceof ECCiphertext) || ciphertext.curve !== this.curve) return false;
    if (!(decFactor instanceof ECPoint) || decFactor.curve !== this.curve) return false;
    if (ciphertext.alpha.isIdentity && !decFactor.isIdentity) return false;
    if (!checkProofScalars(this.curve, proof)) return false;
    const G = ECPoint.generator(this.curve);
    const A = G.mul(proof.response).sub(this.y.mul(proof.challenge));
    const B = ciphertext.alpha.mul(proof.response).sub(decFactor.mul(proof.challenge));
    const expected = buildDecryptionProofTranscript(
      this.curve, electionHash, questionIndex, answerIndex,
      this.y, ciphertext.alpha, ciphertext.beta, decFactor, A, B
    ).challenge(this.curve);
    return proof.challenge === expected;
  }

  toJSONObject(): { curve: CurveName; y: string } {
    return { curve: this.curve, y: this.y.encode() };
  }

  getHash(): string {
    return hashB64(pythonToJSON(this.toJSONObject()));
  }

  static fromJSONObject(d: unknown, expectedCurve?: CurveName): ECPublicKey {
    if (!d || typeof d !== 'object') throw new Error('Invalid EC public key object');
    const obj = d as Record<string, unknown>;
    if (typeof obj.curve !== 'string' || typeof obj.y !== 'string') {
      throw new Error('Missing curve or y in EC public key');
    }
    const spec = getCurve(obj.curve);
    if (expectedCurve !== undefined && spec.name !== expectedCurve) {
      throw new Error(`Public key curve ${spec.name} does not match expected ${expectedCurve}`);
    }
    const y = ECPoint.decode(spec.name, obj.y);
    const pk = new ECPublicKey(spec.name, y);
    pk.validate();
    return pk;
  }
}

export class ECSecretKey {
  readonly isEC = true;
  readonly curve: CurveName;
  readonly x: bigint;
  readonly pk: ECPublicKey;

  constructor(curve: CurveName, x: bigint, pk: ECPublicKey) {
    const spec = getCurve(curve);
    if (typeof x !== 'bigint' || x < 1n || x >= spec.n) {
      throw new Error('Secret key scalar must be in [1, n - 1]');
    }
    if (pk.curve !== curve) {
      throw new Error('Public key curve mismatch');
    }
    this.curve = curve;
    this.x = x;
    this.pk = pk;
  }

  checkKeyMatch(): boolean {
    const computed = ECPoint.generator(this.curve).mul(this.x);
    return computed.equals(this.pk.y);
  }

  proveKnowledge(electionUuid: string, trusteeUuid: string): ECDLogProof {
    const spec = CURVES[this.curve];
    const w = randomScalar(this.curve);
    const G = ECPoint.generator(this.curve);
    const A = G.mul(w);
    const c = buildKeyProofTranscript(this.curve, electionUuid, trusteeUuid, this.pk.y, A).challenge(this.curve);
    const s = mod(w + this.x * c, spec.n);
    return new ECDLogProof(this.curve, c, s, '');
  }

  decryptionFactor(ciphertext: ECCiphertext): ECPoint {
    if (ciphertext.curve !== this.curve) throw new Error('Ciphertext curve mismatch');
    return ciphertext.alpha.mul(this.x);
  }

  decryptionFactorAndProof(
    ciphertext: ECCiphertext,
    electionHash: string,
    questionIndex: number,
    answerIndex: number
  ): { decryption_factor: ECPoint; decryption_proof: ECZKProof } {
    const spec = CURVES[this.curve];
    const decFactor = this.decryptionFactor(ciphertext);
    const w = randomScalar(this.curve);
    const G = ECPoint.generator(this.curve);
    const A = G.mul(w);
    const B = ciphertext.alpha.mul(w);
    const c = buildDecryptionProofTranscript(
      this.curve, electionHash, questionIndex, answerIndex,
      this.pk.y, ciphertext.alpha, ciphertext.beta, decFactor, A, B
    ).challenge(this.curve);
    const s = mod(w + this.x * c, spec.n);
    return {
      decryption_factor: decFactor,
      decryption_proof: new ECZKProof(this.curve, c, s, ''),
    };
  }

  toJSONObject(): { public_key: { curve: CurveName; y: string }; x: string } {
    return {
      public_key: this.pk.toJSONObject(),
      x: encodeScalar(this.curve, this.x),
    };
  }

  static generate(curve: CurveName): ECSecretKey {
    const spec = getCurve(curve);
    const x = randomNonZeroScalar(spec.name);
    const y = ECPoint.generator(spec.name).mul(x);
    const pk = new ECPublicKey(spec.name, y);
    return new ECSecretKey(spec.name, x, pk);
  }

  static fromJSONObject(d: unknown, expectedCurve?: CurveName): ECSecretKey {
    if (!d || typeof d !== 'object') throw new Error('Invalid EC secret key object');
    const obj = d as Record<string, unknown>;
    if (!('public_key' in obj) || typeof obj.x !== 'string') {
      throw new Error('Missing public_key or x in EC secret key');
    }
    const pk = ECPublicKey.fromJSONObject(obj.public_key, expectedCurve);
    const x = decodeScalar(pk.curve, obj.x);
    if (x === 0n) throw new Error('Secret key scalar cannot be zero');
    return new ECSecretKey(pk.curve, x, pk);
  }
}

export class ECCiphertext {
  readonly isEC = true;
  readonly curve: CurveName;
  readonly alpha: ECPoint;
  readonly beta: ECPoint;
  pk: ECPublicKey | null;

  constructor(curve: CurveName, alpha: ECPoint, beta: ECPoint, pk: ECPublicKey | null = null) {
    getCurve(curve);
    if (alpha.curve !== curve || beta.curve !== curve) {
      throw new Error('Ciphertext point curve mismatch');
    }
    this.curve = curve;
    this.alpha = alpha;
    this.beta = beta;
    this.pk = pk;
  }

  multiply(other: ECCiphertext | number): ECCiphertext {
    if (other === 0 || other === 1) return this;
    if (!(other instanceof ECCiphertext)) {
      throw new Error('Cannot combine ECCiphertext with incompatible type');
    }
    if (this.curve !== other.curve) {
      throw new Error(`Cannot add ciphertexts on different curves: ${this.curve} vs ${other.curve}`);
    }
    if (!this.pk || !other.pk || !this.pk.equals(other.pk)) {
      throw new Error('Cannot add ciphertexts under different public keys');
    }
    return new ECCiphertext(this.curve, this.alpha.add(other.alpha), this.beta.add(other.beta), this.pk);
  }

  equals(other: unknown): boolean {
    if (!(other instanceof ECCiphertext)) return false;
    return this.curve === other.curve && this.alpha.equals(other.alpha) && this.beta.equals(other.beta);
  }

  checkGroupMembership(pk: ECPublicKey): boolean {
    if (!(pk instanceof ECPublicKey) || pk.curve !== this.curve) return false;
    if (this.alpha.curve !== pk.curve || this.beta.curve !== pk.curve) return false;
    if (this.alpha.isIdentity) return false;
    return true;
  }

  generateDisjunctiveProof(
    plaintexts: number[],
    realIndex: number,
    randomness: bigint,
    electionHash: string,
    questionIndex: number,
    answerIndex: number | null
  ): ECZKDisjunctiveProof {
    if (!this.pk) throw new Error('Ciphertext has no public key');
    const spec = CURVES[this.curve];
    const G = ECPoint.generator(this.curve);
    const num = plaintexts.length;
    if (realIndex < 0 || realIndex >= num) {
      throw new Error(`Invalid realIndex ${realIndex}`);
    }

    const commitments: Array<[ECPoint, ECPoint]> = new Array(num);
    const challenges: bigint[] = new Array(num);
    const responses: bigint[] = new Array(num);

    for (let i = 0; i < num; i++) {
      if (i !== realIndex) {
        const cI = randomScalar(this.curve);
        const sI = randomScalar(this.curve);
        const betaMinusMG = this.beta.sub(G.mul(BigInt(plaintexts[i])));
        const aI = G.mul(sI).sub(this.alpha.mul(cI));
        const bI = this.pk.y.mul(sI).sub(betaMinusMG.mul(cI));
        challenges[i] = cI;
        responses[i] = sI;
        commitments[i] = [aI, bI];
      }
    }

    const w = randomScalar(this.curve);
    commitments[realIndex] = [G.mul(w), this.pk.y.mul(w)];

    const totalChallenge =
      answerIndex !== null
        ? buildChoiceProofTranscript(
            this.curve, electionHash, questionIndex, answerIndex,
            this.pk.y, this.alpha, this.beta, plaintexts, commitments
          ).challenge(this.curve)
        : buildOverallProofTranscript(
            this.curve, electionHash, questionIndex,
            this.pk.y, this.alpha, this.beta, plaintexts, commitments
          ).challenge(this.curve);

    let simSum = 0n;
    for (let i = 0; i < num; i++) {
      if (i !== realIndex) {
        simSum = (simSum + challenges[i]) % spec.n;
      }
    }
    const realC = mod(totalChallenge - simSum, spec.n);
    const realS = mod(w + randomness * realC, spec.n);
    challenges[realIndex] = realC;
    responses[realIndex] = realS;

    const proofs: ECZKProof[] = [];
    for (let i = 0; i < num; i++) {
      proofs.push(new ECZKProof(this.curve, challenges[i], responses[i], ''));
    }
    return new ECZKDisjunctiveProof(this.curve, proofs);
  }

  verifyDisjunctiveProof(
    plaintexts: number[],
    proof: ECZKDisjunctiveProof | null,
    electionHash: string,
    questionIndex: number,
    answerIndex: number | null
  ): boolean {
    if (!this.pk || this.pk.y.isIdentity) return false;
    if (!(proof instanceof ECZKDisjunctiveProof) || proof.curve !== this.curve) return false;
    if (plaintexts.length === 0 || plaintexts.length !== proof.proofs.length) return false;

    const spec = CURVES[this.curve];
    const G = ECPoint.generator(this.curve);
    const commitments: Array<[ECPoint, ECPoint]> = [];
    let challengeSum = 0n;

    for (let i = 0; i < plaintexts.length; i++) {
      const sub = proof.proofs[i];
      if (!(sub instanceof ECZKProof) || !checkProofScalars(this.curve, sub)) return false;
      const betaMinusMG = this.beta.sub(G.mul(BigInt(plaintexts[i])));
      const aI = G.mul(sub.response).sub(this.alpha.mul(sub.challenge));
      const bI = this.pk.y.mul(sub.response).sub(betaMinusMG.mul(sub.challenge));
      commitments.push([aI, bI]);
      challengeSum = (challengeSum + sub.challenge) % spec.n;
    }

    const expected =
      answerIndex !== null
        ? buildChoiceProofTranscript(
            this.curve, electionHash, questionIndex, answerIndex,
            this.pk.y, this.alpha, this.beta, plaintexts, commitments
          ).challenge(this.curve)
        : buildOverallProofTranscript(
            this.curve, electionHash, questionIndex,
            this.pk.y, this.alpha, this.beta, plaintexts, commitments
          ).challenge(this.curve);

    return challengeSum === expected;
  }

  decrypt(decryptionFactors: ECPoint[]): ECPoint {
    let running = this.beta;
    for (const df of decryptionFactors) {
      if (!(df instanceof ECPoint) || df.curve !== this.curve) {
        throw new Error(`Invalid decryption factor for curve ${this.curve}`);
      }
      running = running.sub(df);
    }
    return running;
  }

  toJSONObject(): { alpha: string; beta: string } {
    return {
      alpha: this.alpha.encode(),
      beta: this.beta.encode(),
    };
  }

  static fromJSONObject(d: unknown, curve: CurveName, pk: ECPublicKey | null = null): ECCiphertext {
    if (!d || typeof d !== 'object') throw new Error('Invalid EC ciphertext object');
    const obj = d as Record<string, unknown>;
    if (typeof obj.alpha !== 'string' || typeof obj.beta !== 'string') {
      throw new Error('Missing alpha or beta in EC ciphertext');
    }
    const alpha = ECPoint.decode(curve, obj.alpha);
    const beta = ECPoint.decode(curve, obj.beta);
    return new ECCiphertext(curve, alpha, beta, pk);
  }
}
