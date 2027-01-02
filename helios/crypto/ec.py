"""
Elliptic-Curve Exponential ElGamal for Helios (NIST P-384 and P-521).

Implements:
- Strict canonical base64url SEC1 compressed point and fixed-width scalar codecs
- Prime-order curve arithmetic over pycryptodome's Crypto.PublicKey.ECC
- Exponential ElGamal encryption, homomorphic addition, and joint decryption
- Compact strong Fiat-Shamir proofs (Chaum-Pedersen, CDS disjunctive, Schnorr key PoK)
"""

import base64
import hashlib
import re
import secrets
import struct

from Crypto.PublicKey import ECC


class CurveSpec(object):
  def __init__(self, name, datatype_prefix, coord_len, p, b, n, gx, gy, hash_fn):
    self.name = name
    self.datatype_prefix = datatype_prefix
    self.coord_len = coord_len
    self.point_byte_len = coord_len + 1
    self.point_b64_len = _b64url_len(self.point_byte_len)
    self.scalar_b64_len = _b64url_len(coord_len)
    self.p = p
    self.a = p - 3
    self.b = b
    self.n = n
    self.gx = gx
    self.gy = gy
    self.hash_fn = hash_fn
    self._G = ECC.EccPoint(gx, gy, curve=name)
    self._O = self._G.point_at_infinity()


def _b64url_len(byte_len):
  q, r = divmod(byte_len, 3)
  return 4 * q + (0 if r == 0 else r + 1)


# Official NIST FIPS 186-4 / SEC2 parameters for P-384 (secp384r1) and P-521 (secp521r1)
CURVES = {
  'P-384': CurveSpec(
    name='P-384',
    datatype_prefix='2026/p384',
    coord_len=48,
    p=0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeffffffff0000000000000000ffffffff,
    b=0xb3312fa7e23ee7e4988e056be3f82d19181d9c6efe8141120314088f5013875ac656398d8a2ed19d2a85c8edd3ec2aef,
    n=0xffffffffffffffffffffffffffffffffffffffffffffffffc7634d81f4372ddf581a0db248b0a77aecec196accc52973,
    gx=0xaa87ca22be8b05378eb1c71ef320ad746e1d3b628ba79b9859f741e082542a385502f25dbf55296c3a545e3872760ab7,
    gy=0x3617de4a96262c6f5d9e98bf9292dc29f8f41dbd289a147ce9da3113b5f0b8c00a60b1ce1d7e819d7a431d7c90ea0e5f,
    hash_fn=hashlib.sha384,
  ),
  'P-521': CurveSpec(
    name='P-521',
    datatype_prefix='2026/p521',
    coord_len=66,
    p=0x01ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff,
    b=0x0051953eb9618e1c9a1f929a21a0b68540eea2da725b99b315f3b8b489918ef109e156193951ec7e937b1652c0bd3bb1bf073573df883d2c34f1ef451fd46b503f00,
    n=0x01fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffa51868783bf2f966b7fcc0148f709a5d03bb5c9b8899c47aebb6fb71e91386409,
    gx=0x00c6858e06b70404e9cd9e3ecb662395b4429c648139053fb521f828af606b4d3dbaa14b5e77efe75928fe1dc127a2ffa8de3348b3c1856a429bf97e7e31c2e5bd66,
    gy=0x011839296a789a3bc0045c8a5fb42c7d1bd998f54449579b446817afbd17273e662c97ee72995ef42640c550b9013fad0761353c7086a272c24088be94769fd16650,
    hash_fn=hashlib.sha512,
  ),
}

DATATYPE_PREFIX_TO_CURVE = {spec.datatype_prefix: name for name, spec in CURVES.items()}

DOMAIN_CHOICE_PROOF = "helios-ec-2026:choice-proof:v1"
DOMAIN_OVERALL_PROOF = "helios-ec-2026:overall-proof:v1"
DOMAIN_DECRYPTION_PROOF = "helios-ec-2026:decryption-proof:v1"
DOMAIN_KEY_PROOF = "helios-ec-2026:key-proof:v1"

_B64URL_RE = re.compile(r'^[A-Za-z0-9_-]+$')


def get_curve(name):
  if not isinstance(name, str) or name not in CURVES:
    raise ValueError("Unsupported curve: %r" % (name,))
  return CURVES[name]


def curve_for_datatype(datatype):
  """
  Return the curve name ('P-384' or 'P-521') for a curve election/object datatype,
  or None for non-curve (legacy) datatypes.
  """
  if not datatype or '/' not in datatype:
    return None
  prefix = datatype.rsplit('/', 1)[0]
  return DATATYPE_PREFIX_TO_CURVE.get(prefix)


def b64url_encode(raw):
  return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def b64url_decode(s, expected_byte_len):
  if not isinstance(s, str):
    raise ValueError("Expected base64url string, got %r" % (type(s).__name__,))
  expected_str_len = _b64url_len(expected_byte_len)
  if len(s) != expected_str_len:
    raise ValueError("Invalid base64url length %d (expected %d)" % (len(s), expected_str_len))
  if not _B64URL_RE.fullmatch(s):
    raise ValueError("Non-canonical base64url characters")
  pad_len = (4 - (len(s) % 4)) % 4
  raw = base64.urlsafe_b64decode((s + ('=' * pad_len)).encode('ascii'))
  if len(raw) != expected_byte_len:
    raise ValueError("Decoded byte length %d != %d" % (len(raw), expected_byte_len))
  if b64url_encode(raw) != s:
    raise ValueError("Non-canonical base64url encoding (trailing bits set)")
  return raw


def encode_scalar(curve, value):
  spec = get_curve(curve)
  if not isinstance(value, int) or isinstance(value, bool):
    raise ValueError("Scalar must be an int")
  if not (0 <= value < spec.n):
    raise ValueError("Scalar out of range [0, n)")
  return b64url_encode(value.to_bytes(spec.coord_len, 'big'))


def decode_scalar(curve, s):
  spec = get_curve(curve)
  raw = b64url_decode(s, spec.coord_len)
  val = int.from_bytes(raw, 'big')
  if not (0 <= val < spec.n):
    raise ValueError("Scalar out of range [0, n)")
  return val


def random_scalar(curve):
  """Uniformly sample an integer in [0, n)."""
  return secrets.randbelow(get_curve(curve).n)


def random_nonzero_scalar(curve):
  """Uniformly sample an integer in [1, n - 1]."""
  return 1 + secrets.randbelow(get_curve(curve).n - 1)


class ECPoint(object):
  """Immutable point on a NIST prime-order curve with strict SEC1 + base64url codec."""

  __slots__ = ('curve', '_point', '_is_identity', '_x', '_y')

  def __init__(self, curve, point, _is_identity=None, _x=None, _y=None):
    self.curve = curve
    self._point = point
    if _is_identity is None:
      self._is_identity = point.is_point_at_infinity()
    else:
      self._is_identity = _is_identity
    self._x = None if self._is_identity else _x
    self._y = None if self._is_identity else _y

  def _ensure_affine(self):
    if not self._is_identity and self._x is None:
      self._x = int(self._point.x)
      self._y = int(self._point.y)

  @property
  def is_identity(self):
    return self._is_identity

  @property
  def x(self):
    self._ensure_affine()
    return self._x

  @property
  def y(self):
    self._ensure_affine()
    return self._y

  @classmethod
  def identity(cls, curve):
    return _IDENTITY_POINTS[curve]

  @classmethod
  def generator(cls, curve):
    return _GENERATOR_POINTS[curve]

  @classmethod
  def from_bytes(cls, curve, raw):
    spec = get_curve(curve)
    if not isinstance(raw, (bytes, bytearray)):
      raise ValueError("Expected bytes")
    raw = bytes(raw)
    if raw == b'\x00':
      return cls.identity(curve)
    if len(raw) != spec.point_byte_len:
      raise ValueError("Invalid point byte length %d for %s" % (len(raw), curve))
    prefix = raw[0]
    if prefix not in (0x02, 0x03):
      raise ValueError("Invalid compressed point prefix 0x%02x" % prefix)
    x = int.from_bytes(raw[1:], 'big')
    if not (0 <= x < spec.p):
      raise ValueError("Point x coordinate not below field prime p")
    rhs = (pow(x, 3, spec.p) - 3 * x + spec.b) % spec.p
    # Both P-384 and P-521 have p == 3 (mod 4)
    y = pow(rhs, (spec.p + 1) // 4, spec.p)
    if (y * y) % spec.p != rhs or y == 0:
      raise ValueError("Point is not on curve %s" % curve)
    if (y & 1) != (prefix & 1):
      y = spec.p - y
    pt = ECC.EccPoint(x, y, curve=curve)
    return cls(curve, pt, _is_identity=False, _x=x, _y=y)

  @classmethod
  def decode(cls, curve, s):
    spec = get_curve(curve)
    if not isinstance(s, str):
      raise ValueError("Expected base64url string for point")
    if s == "AA":
      return cls.identity(curve)
    raw = b64url_decode(s, spec.point_byte_len)
    return cls.from_bytes(curve, raw)

  def to_bytes(self):
    if self._is_identity:
      return b'\x00'
    self._ensure_affine()
    spec = CURVES[self.curve]
    prefix = 0x02 | (self._y & 1)
    return bytes([prefix]) + self._x.to_bytes(spec.coord_len, 'big')

  def encode(self):
    if self._is_identity:
      return "AA"
    return b64url_encode(self.to_bytes())

  def __add__(self, other):
    if not isinstance(other, ECPoint):
      return NotImplemented
    if self.curve != other.curve:
      raise ValueError("Cannot add points on different curves: %s vs %s" % (self.curve, other.curve))
    if self._is_identity:
      return other
    if other._is_identity:
      return self
    return ECPoint(self.curve, self._point + other._point)

  def __neg__(self):
    if self._is_identity:
      return self
    if self._x is not None:
      return ECPoint(self.curve, -self._point, _is_identity=False, _x=self._x, _y=CURVES[self.curve].p - self._y)
    return ECPoint(self.curve, -self._point, _is_identity=False)

  def __sub__(self, other):
    if not isinstance(other, ECPoint):
      return NotImplemented
    if self.curve != other.curve:
      raise ValueError("Cannot subtract points on different curves: %s vs %s" % (self.curve, other.curve))
    if other._is_identity:
      return self
    if self._is_identity:
      return -other
    return ECPoint(self.curve, self._point + (-other._point))

  def mul(self, scalar):
    if not isinstance(scalar, int) or isinstance(scalar, bool):
      raise TypeError("Scalar must be an int")
    spec = CURVES[self.curve]
    k = scalar % spec.n
    if k == 0 or self._is_identity:
      return ECPoint.identity(self.curve)
    return ECPoint(self.curve, self._point * k)

  def __rmul__(self, scalar):
    return self.mul(scalar)

  def __eq__(self, other):
    if not isinstance(other, ECPoint):
      return False
    if self.curve != other.curve or self._is_identity != other._is_identity:
      return False
    if self._is_identity:
      return True
    self._ensure_affine()
    other._ensure_affine()
    return self._x == other._x and self._y == other._y

  def __hash__(self):
    if self._is_identity:
      return hash((self.curve, None, None))
    self._ensure_affine()
    return hash((self.curve, self._x, self._y))

  def __repr__(self):
    if self._is_identity:
      return "ECPoint(%s, identity)" % self.curve
    return "ECPoint(%s, %s)" % (self.curve, self.encode()[:16] + "...")


_IDENTITY_POINTS = {
  name: ECPoint(name, spec._O, _is_identity=True)
  for name, spec in CURVES.items()
}
_GENERATOR_POINTS = {
  name: ECPoint(name, spec._G, _is_identity=False, _x=spec.gx, _y=spec.gy)
  for name, spec in CURVES.items()
}


class Transcript(object):
  """Length-prefixed Fiat-Shamir transcript builder."""

  def __init__(self):
    self._buf = bytearray()

  def append_bytes(self, data):
    self._buf.extend(struct.pack('>I', len(data)))
    self._buf.extend(data)

  def append_str(self, s):
    if not isinstance(s, str):
      raise TypeError("Expected str for transcript frame, got %r" % (type(s).__name__,))
    self.append_bytes(s.encode('utf-8'))

  def append_uint32(self, value):
    if not isinstance(value, int) or isinstance(value, bool) or not (0 <= value < (1 << 32)):
      raise ValueError("Expected uint32, got %r" % (value,))
    self.append_bytes(struct.pack('>I', value))

  def append_point(self, point):
    if not isinstance(point, ECPoint):
      raise TypeError("Expected ECPoint for transcript frame")
    self.append_bytes(point.to_bytes())

  def to_bytes(self):
    return bytes(self._buf)

  def challenge(self, curve):
    spec = get_curve(curve)
    digest = spec.hash_fn(self._buf).digest()
    return int.from_bytes(digest, 'big') % spec.n


def _plaintext_int(pt):
  if isinstance(pt, ECPlaintext):
    return pt.m
  if isinstance(pt, int) and not isinstance(pt, bool):
    return pt
  raise TypeError("Expected ECPlaintext or int, got %r" % (type(pt).__name__,))


def build_choice_proof_transcript(curve, election_hash, question_index, answer_index,
                                  pk_y, alpha, beta, plaintexts, commitments):
  t = Transcript()
  t.append_str(DOMAIN_CHOICE_PROOF)
  t.append_str(curve)
  t.append_str(election_hash)
  t.append_uint32(question_index)
  t.append_uint32(answer_index)
  t.append_point(pk_y)
  t.append_point(alpha)
  t.append_point(beta)
  t.append_uint32(len(plaintexts))
  for pt in plaintexts:
    t.append_uint32(_plaintext_int(pt))
  for A, B in commitments:
    t.append_point(A)
    t.append_point(B)
  return t


def build_overall_proof_transcript(curve, election_hash, question_index,
                                   pk_y, alpha, beta, plaintexts, commitments):
  t = Transcript()
  t.append_str(DOMAIN_OVERALL_PROOF)
  t.append_str(curve)
  t.append_str(election_hash)
  t.append_uint32(question_index)
  t.append_point(pk_y)
  t.append_point(alpha)
  t.append_point(beta)
  t.append_uint32(len(plaintexts))
  for pt in plaintexts:
    t.append_uint32(_plaintext_int(pt))
  for A, B in commitments:
    t.append_point(A)
    t.append_point(B)
  return t


def build_decryption_proof_transcript(curve, election_hash, question_index, answer_index,
                                      trustee_pk_y, alpha, beta, dec_factor, A, B):
  t = Transcript()
  t.append_str(DOMAIN_DECRYPTION_PROOF)
  t.append_str(curve)
  t.append_str(election_hash)
  t.append_uint32(question_index)
  t.append_uint32(answer_index)
  t.append_point(trustee_pk_y)
  t.append_point(alpha)
  t.append_point(beta)
  t.append_point(dec_factor)
  t.append_point(A)
  t.append_point(B)
  return t


def build_key_proof_transcript(curve, election_uuid, trustee_uuid, trustee_pk_y, A):
  t = Transcript()
  t.append_str(DOMAIN_KEY_PROOF)
  t.append_str(curve)
  t.append_str(election_uuid)
  t.append_str(trustee_uuid)
  t.append_point(trustee_pk_y)
  t.append_point(A)
  return t


def _check_proof_scalars(curve, proof):
  spec = get_curve(curve)
  if not isinstance(proof.commitment, str) or proof.commitment != "":
    return False
  if not isinstance(proof.challenge, int) or isinstance(proof.challenge, bool):
    return False
  if not isinstance(proof.response, int) or isinstance(proof.response, bool):
    return False
  return (0 <= proof.challenge < spec.n) and (0 <= proof.response < spec.n)


class ECCryptosystem(object):
  is_ec = True

  def __init__(self, curve='P-384'):
    get_curve(curve)
    self.curve = curve

  def generate_keypair(self):
    kp = ECKeyPair(self.curve)
    kp.generate()
    return kp


class ECKeyPair(object):
  is_ec = True

  def __init__(self, curve='P-384'):
    get_curve(curve)
    self.curve = curve
    self.pk = ECPublicKey(curve=curve)
    self.sk = ECSecretKey(curve=curve)

  def generate(self):
    x = random_nonzero_scalar(self.curve)
    y = ECPoint.generator(self.curve).mul(x)
    self.pk = ECPublicKey(curve=self.curve, y=y)
    self.sk = ECSecretKey(curve=self.curve, x=x, public_key=self.pk)


class ECPublicKey(object):
  is_ec = True

  def __init__(self, curve=None, y=None):
    if curve is not None:
      get_curve(curve)
    self.curve = curve
    self.y = y

  @property
  def q(self):
    return get_curve(self.curve).n

  def validate(self):
    get_curve(self.curve)
    if not isinstance(self.y, ECPoint) or self.y.curve != self.curve:
      raise ValueError("Invalid public key point for curve %s" % self.curve)
    if self.y.is_identity:
      raise ValueError("Public key cannot be the identity point")

  def identity_ciphertext(self):
    O = ECPoint.identity(self.curve)
    return ECCiphertext(alpha=O, beta=O, pk=self, curve=self.curve)

  def encrypt_with_r(self, plaintext, r):
    self.validate()
    spec = get_curve(self.curve)
    if not isinstance(r, int) or isinstance(r, bool) or not (1 <= r < spec.n):
      raise ValueError("Encryption randomness must be in [1, n - 1]")
    m = _plaintext_int(plaintext)
    G = ECPoint.generator(self.curve)
    alpha = G.mul(r)
    beta = G.mul(m) + self.y.mul(r)
    return ECCiphertext(alpha=alpha, beta=beta, pk=self, curve=self.curve)

  def encrypt_return_r(self, plaintext):
    r = random_nonzero_scalar(self.curve)
    return [self.encrypt_with_r(plaintext, r), r]

  def encrypt(self, plaintext):
    return self.encrypt_return_r(plaintext)[0]

  def __mul__(self, other):
    if isinstance(other, int) and (other == 0 or other == 1):
      return self
    if not isinstance(other, ECPublicKey):
      raise TypeError("Incompatible public key type: %r" % (type(other).__name__,))
    if self.curve != other.curve:
      raise ValueError("Incompatible public key curves: %s vs %s" % (self.curve, other.curve))
    return ECPublicKey(curve=self.curve, y=self.y + other.y)

  def __eq__(self, other):
    if not isinstance(other, ECPublicKey):
      return False
    return self.curve == other.curve and self.y == other.y

  def verify_sk_proof(self, dlog_proof, election_uuid=None, trustee_uuid=None):
    if not isinstance(dlog_proof, ECDLogProof):
      return False
    if not isinstance(self.y, ECPoint) or self.y.curve != self.curve or self.y.is_identity:
      return False
    if not _check_proof_scalars(self.curve, dlog_proof):
      return False
    if election_uuid is None or trustee_uuid is None:
      return False
    G = ECPoint.generator(self.curve)
    A = G.mul(dlog_proof.response) - self.y.mul(dlog_proof.challenge)
    expected = build_key_proof_transcript(
      self.curve, election_uuid, trustee_uuid, self.y, A
    ).challenge(self.curve)
    return dlog_proof.challenge == expected

  def verify_decryption_factor(self, ciphertext, dec_factor, proof,
                               election_hash, question_index, answer_index):
    if not isinstance(proof, ECZKProof):
      return False
    if not isinstance(self.y, ECPoint) or self.y.curve != self.curve or self.y.is_identity:
      return False
    if not isinstance(ciphertext, ECCiphertext) or ciphertext.curve != self.curve:
      return False
    if not isinstance(dec_factor, ECPoint) or dec_factor.curve != self.curve:
      return False
    if ciphertext.alpha.is_identity and not dec_factor.is_identity:
      return False
    if not _check_proof_scalars(self.curve, proof):
      return False
    G = ECPoint.generator(self.curve)
    A = G.mul(proof.response) - self.y.mul(proof.challenge)
    B = ciphertext.alpha.mul(proof.response) - dec_factor.mul(proof.challenge)
    expected = build_decryption_proof_transcript(
      self.curve, election_hash, question_index, answer_index,
      self.y, ciphertext.alpha, ciphertext.beta, dec_factor, A, B
    ).challenge(self.curve)
    return proof.challenge == expected

  def to_dict(self):
    return {'curve': self.curve, 'y': self.y.encode()}

  toJSONDict = to_dict

  @classmethod
  def from_dict(cls, d, expected_curve=None):
    if not isinstance(d, dict) or 'curve' not in d or 'y' not in d:
      raise ValueError("Invalid EC public key dict")
    curve = d['curve']
    get_curve(curve)
    if expected_curve is not None and curve != expected_curve:
      raise ValueError("Public key curve %s does not match expected %s" % (curve, expected_curve))
    y = ECPoint.decode(curve, d['y'])
    pk = cls(curve=curve, y=y)
    pk.validate()
    return pk

  fromJSONDict = from_dict


class ECSecretKey(object):
  is_ec = True

  def __init__(self, curve=None, x=None, public_key=None):
    if curve is not None:
      get_curve(curve)
    self.curve = curve
    self.x = x
    self.public_key = public_key

  @property
  def pk(self):
    return self.public_key

  def decryption_factor(self, ciphertext):
    if not isinstance(ciphertext, ECCiphertext) or ciphertext.curve != self.curve:
      raise ValueError("Ciphertext curve mismatch")
    return ciphertext.alpha.mul(self.x)

  def decryption_factor_and_proof(self, ciphertext, election_hash, question_index, answer_index):
    spec = get_curve(self.curve)
    dec_factor = self.decryption_factor(ciphertext)
    w = random_scalar(self.curve)
    G = ECPoint.generator(self.curve)
    A = G.mul(w)
    B = ciphertext.alpha.mul(w)
    c = build_decryption_proof_transcript(
      self.curve, election_hash, question_index, answer_index,
      self.pk.y, ciphertext.alpha, ciphertext.beta, dec_factor, A, B
    ).challenge(self.curve)
    s = (w + self.x * c) % spec.n
    return dec_factor, ECZKProof(commitment="", challenge=c, response=s, curve=self.curve)

  def prove_sk(self, election_uuid, trustee_uuid):
    spec = get_curve(self.curve)
    w = random_scalar(self.curve)
    G = ECPoint.generator(self.curve)
    A = G.mul(w)
    c = build_key_proof_transcript(
      self.curve, election_uuid, trustee_uuid, self.pk.y, A
    ).challenge(self.curve)
    s = (w + self.x * c) % spec.n
    return ECDLogProof(commitment="", challenge=c, response=s, curve=self.curve)

  def to_dict(self):
    return {
      'public_key': self.public_key.to_dict(),
      'x': encode_scalar(self.curve, self.x),
    }

  toJSONDict = to_dict

  @classmethod
  def from_dict(cls, d, expected_curve=None):
    if not isinstance(d, dict) or 'x' not in d or 'public_key' not in d:
      raise ValueError("Invalid EC secret key dict")
    pk = ECPublicKey.from_dict(d['public_key'], expected_curve=expected_curve)
    x = decode_scalar(pk.curve, d['x'])
    if x == 0:
      raise ValueError("Secret key scalar cannot be zero")
    return cls(curve=pk.curve, x=x, public_key=pk)

  fromJSONDict = from_dict


class ECPlaintext(object):
  is_ec = True

  def __init__(self, m=None, pk=None):
    self.m = m
    self.pk = pk


class _TallyCellAccumulator(object):
  """
  Mutable in-place accumulator for fast homomorphic tallying over EC points.
  Owns private pycryptodome EccPoint copies so immutable ECPoint instances are
  never mutated.
  """
  __slots__ = ('curve', 'pk', '_alpha', '_beta')

  def __init__(self, pk):
    self.curve = pk.curve
    self.pk = pk
    self._alpha = None
    self._beta = None

  def add(self, ct):
    if not isinstance(ct, ECCiphertext):
      raise TypeError("Cannot accumulate %r into EC tally" % (type(ct).__name__,))
    if ct.curve != self.curve:
      raise ValueError("Cannot add ciphertexts on different curves: %s vs %s" % (self.curve, ct.curve))
    if ct.pk is None or ct.pk != self.pk:
      raise ValueError("Cannot add ciphertexts under different public keys")
    if not ct.alpha.is_identity:
      if self._alpha is None:
        self._alpha = ct.alpha._point.copy()
      else:
        self._alpha += ct.alpha._point
    if not ct.beta.is_identity:
      if self._beta is None:
        self._beta = ct.beta._point.copy()
      else:
        self._beta += ct.beta._point

  def to_ciphertext(self):
    O = ECPoint.identity(self.curve)
    alpha = O if (self._alpha is None or self._alpha.is_point_at_infinity()) else ECPoint(self.curve, self._alpha.copy())
    beta = O if (self._beta is None or self._beta.is_point_at_infinity()) else ECPoint(self.curve, self._beta.copy())
    return ECCiphertext(alpha=alpha, beta=beta, pk=self.pk, curve=self.curve)


class ECCiphertext(object):
  is_ec = True

  def __init__(self, alpha=None, beta=None, pk=None, curve=None):
    self.alpha = alpha
    self.beta = beta
    self.pk = pk
    self._curve = curve

  @property
  def curve(self):
    if self._curve is not None:
      return self._curve
    if self.pk is not None:
      return self.pk.curve
    if isinstance(self.alpha, ECPoint):
      return self.alpha.curve
    return None

  @curve.setter
  def curve(self, value):
    self._curve = value

  def __mul__(self, other):
    """Homomorphic addition of ciphertexts (uses * operator for workflow compatibility)."""
    if isinstance(other, int) and (other == 0 or other == 1):
      return self
    if not isinstance(other, ECCiphertext):
      raise TypeError("Cannot combine ECCiphertext with %r" % (type(other).__name__,))
    if self.curve != other.curve:
      raise ValueError("Cannot add ciphertexts on different curves: %s vs %s" % (self.curve, other.curve))
    if self.pk is None or other.pk is None or self.pk != other.pk:
      raise ValueError("Cannot add ciphertexts under different public keys")
    return ECCiphertext(
      alpha=self.alpha + other.alpha,
      beta=self.beta + other.beta,
      pk=self.pk,
      curve=self.curve,
    )

  def __eq__(self, other):
    if not isinstance(other, ECCiphertext):
      return False
    return self.curve == other.curve and self.alpha == other.alpha and self.beta == other.beta

  def check_group_membership(self, pk):
    """For individual ballot choices: valid points on pk.curve and alpha != identity."""
    if not isinstance(pk, ECPublicKey):
      return False
    if not isinstance(self.alpha, ECPoint) or not isinstance(self.beta, ECPoint):
      return False
    if self.alpha.curve != pk.curve or self.beta.curve != pk.curve:
      return False
    if self.alpha.is_identity:
      return False
    return True

  def generate_choice_proof(self, plaintexts, real_index, randomness,
                            election_hash, question_index, answer_index):
    return self._generate_disjunctive_proof(
      plaintexts, real_index, randomness, election_hash, question_index, answer_index
    )

  def generate_overall_proof(self, plaintexts, real_index, randomness,
                             election_hash, question_index):
    return self._generate_disjunctive_proof(
      plaintexts, real_index, randomness, election_hash, question_index, None
    )

  def generate_disjunctive_encryption_proof(self, plaintexts, real_index, randomness,
                                            election_hash, question_index, answer_index=None):
    return self._generate_disjunctive_proof(
      plaintexts, real_index, randomness, election_hash, question_index, answer_index
    )

  def _generate_disjunctive_proof(self, plaintexts, real_index, randomness,
                                  election_hash, question_index, answer_index):
    if self.pk is None:
      raise ValueError("Ciphertext has no public key")
    curve = self.pk.curve
    spec = get_curve(curve)
    G = ECPoint.generator(curve)
    num = len(plaintexts)
    if not (0 <= real_index < num):
      raise ValueError("Invalid real_index %r" % (real_index,))

    # Simulate all non-real branches and sample real nonce from the exact same uniform sampler
    commitments = [None] * num
    challenges = [None] * num
    responses = [None] * num

    for i in range(num):
      if i != real_index:
        c_i = random_scalar(curve)
        s_i = random_scalar(curve)
        m_i = _plaintext_int(plaintexts[i])
        beta_minus_mG = self.beta - G.mul(m_i)
        A_i = G.mul(s_i) - self.alpha.mul(c_i)
        B_i = self.pk.y.mul(s_i) - beta_minus_mG.mul(c_i)
        challenges[i] = c_i
        responses[i] = s_i
        commitments[i] = (A_i, B_i)

    w = random_scalar(curve)
    commitments[real_index] = (G.mul(w), self.pk.y.mul(w))

    if answer_index is not None:
      total_challenge = build_choice_proof_transcript(
        curve, election_hash, question_index, answer_index,
        self.pk.y, self.alpha, self.beta, plaintexts, commitments
      ).challenge(curve)
    else:
      total_challenge = build_overall_proof_transcript(
        curve, election_hash, question_index,
        self.pk.y, self.alpha, self.beta, plaintexts, commitments
      ).challenge(curve)

    sim_sum = sum(c for i, c in enumerate(challenges) if i != real_index) % spec.n
    real_c = (total_challenge - sim_sum) % spec.n
    real_s = (w + randomness * real_c) % spec.n
    challenges[real_index] = real_c
    responses[real_index] = real_s

    proofs = [
      ECZKProof(commitment="", challenge=challenges[i], response=responses[i], curve=curve)
      for i in range(num)
    ]
    return ECZKDisjunctiveProof(proofs=proofs, curve=curve)

  def verify_choice_proof(self, plaintexts, proof, election_hash, question_index, answer_index):
    return self._verify_disjunctive_proof(
      plaintexts, proof, election_hash, question_index, answer_index
    )

  def verify_overall_proof(self, plaintexts, proof, election_hash, question_index):
    return self._verify_disjunctive_proof(
      plaintexts, proof, election_hash, question_index, None
    )

  def verify_disjunctive_encryption_proof(self, plaintexts, proof,
                                          election_hash, question_index, answer_index=None):
    return self._verify_disjunctive_proof(
      plaintexts, proof, election_hash, question_index, answer_index
    )

  def _verify_disjunctive_proof(self, plaintexts, proof,
                                election_hash, question_index, answer_index):
    if self.pk is None or not isinstance(self.pk, ECPublicKey):
      return False
    curve = self.pk.curve
    spec = get_curve(curve)
    if self.pk.y is None or self.pk.y.is_identity:
      return False
    if not isinstance(proof, ECZKDisjunctiveProof) or proof.proofs is None:
      return False
    if len(plaintexts) != len(proof.proofs) or len(plaintexts) == 0:
      return False
    if not isinstance(self.alpha, ECPoint) or not isinstance(self.beta, ECPoint):
      return False
    if self.alpha.curve != curve or self.beta.curve != curve:
      return False

    G = ECPoint.generator(curve)
    commitments = []
    challenge_sum = 0

    for i, sub in enumerate(proof.proofs):
      if not isinstance(sub, ECZKProof) or not _check_proof_scalars(curve, sub):
        return False
      m_i = _plaintext_int(plaintexts[i])
      beta_minus_mG = self.beta - G.mul(m_i)
      A_i = G.mul(sub.response) - self.alpha.mul(sub.challenge)
      B_i = self.pk.y.mul(sub.response) - beta_minus_mG.mul(sub.challenge)
      commitments.append((A_i, B_i))
      challenge_sum = (challenge_sum + sub.challenge) % spec.n

    if answer_index is not None:
      expected = build_choice_proof_transcript(
        curve, election_hash, question_index, answer_index,
        self.pk.y, self.alpha, self.beta, plaintexts, commitments
      ).challenge(curve)
    else:
      expected = build_overall_proof_transcript(
        curve, election_hash, question_index,
        self.pk.y, self.alpha, self.beta, plaintexts, commitments
      ).challenge(curve)

    return challenge_sum == expected

  def decrypt(self, decryption_factors, public_key):
    curve = public_key.curve
    running = self.beta
    for dec_factor in decryption_factors:
      if not isinstance(dec_factor, ECPoint) or dec_factor.curve != curve:
        raise ValueError("Invalid decryption factor for curve %s" % curve)
      running = running - dec_factor
    return running

  def to_dict(self):
    return {'alpha': self.alpha.encode(), 'beta': self.beta.encode()}

  toJSONDict = to_dict

  @classmethod
  def from_dict(cls, d, curve, pk=None):
    if not isinstance(d, dict) or 'alpha' not in d or 'beta' not in d:
      raise ValueError("Invalid EC ciphertext dict")
    alpha = ECPoint.decode(curve, d['alpha'])
    beta = ECPoint.decode(curve, d['beta'])
    return cls(alpha=alpha, beta=beta, pk=pk, curve=curve)


class ECZKProof(object):
  is_ec = True

  def __init__(self, commitment="", challenge=None, response=None, curve=None):
    self.commitment = commitment
    self.challenge = challenge
    self.response = response
    self.curve = curve

  def to_dict(self):
    if not isinstance(self.commitment, str) or self.commitment != "":
      raise ValueError("Curve proof commitment must be empty string")
    return {
      'challenge': encode_scalar(self.curve, self.challenge),
      'commitment': "",
      'response': encode_scalar(self.curve, self.response),
    }

  toJSONDict = to_dict

  @classmethod
  def from_dict(cls, d, curve):
    if not isinstance(d, dict):
      raise ValueError("Invalid EC proof dict")
    if 'commitment' not in d or not isinstance(d['commitment'], str) or d['commitment'] != "":
      raise ValueError("Curve proof commitment must be empty string")
    if 'challenge' not in d or 'response' not in d:
      raise ValueError("Missing challenge or response in EC proof")
    c = decode_scalar(curve, d['challenge'])
    s = decode_scalar(curve, d['response'])
    return cls(commitment="", challenge=c, response=s, curve=curve)


class ECZKDisjunctiveProof(object):
  is_ec = True

  def __init__(self, proofs=None, curve=None):
    self.proofs = proofs
    self.curve = curve

  def to_dict(self):
    return [p.to_dict() for p in self.proofs]

  toJSONDict = to_dict

  @classmethod
  def from_dict(cls, d, curve):
    if not isinstance(d, list):
      raise ValueError("Disjunctive proof must be a list")
    return cls(proofs=[ECZKProof.from_dict(p, curve) for p in d], curve=curve)


class ECDLogProof(object):
  is_ec = True

  def __init__(self, commitment="", challenge=None, response=None, curve=None):
    self.commitment = commitment
    self.challenge = challenge
    self.response = response
    self.curve = curve

  def to_dict(self):
    if not isinstance(self.commitment, str) or self.commitment != "":
      raise ValueError("Curve key proof commitment must be empty string")
    return {
      'challenge': encode_scalar(self.curve, self.challenge),
      'commitment': "",
      'response': encode_scalar(self.curve, self.response),
    }

  toJSONDict = to_dict

  @classmethod
  def from_dict(cls, d, curve):
    if not isinstance(d, dict):
      raise ValueError("Invalid EC DLogProof dict")
    if 'commitment' not in d or not isinstance(d['commitment'], str) or d['commitment'] != "":
      raise ValueError("Curve key proof commitment must be empty string")
    if 'challenge' not in d or 'response' not in d:
      raise ValueError("Missing challenge or response in EC DLogProof")
    c = decode_scalar(curve, d['challenge'])
    s = decode_scalar(curve, d['response'])
    return cls(commitment="", challenge=c, response=s, curve=curve)


class ECDLogTable(object):
  """Discrete log lookup table for small tally counts 0, 1, ..., N on a curve."""

  def __init__(self, curve):
    self.curve = curve
    self._G = ECPoint.generator(curve)
    self._last = ECPoint.identity(curve)
    self.counter = 0
    self.dlogs = {self._last: 0}

  def increment(self):
    self.counter += 1
    self._last = self._last + self._G
    self.dlogs[self._last] = self.counter

  def precompute(self, up_to):
    while self.counter < up_to:
      self.increment()

  def lookup(self, point):
    return self.dlogs.get(point, None)
