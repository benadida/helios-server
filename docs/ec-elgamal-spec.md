# Helios Elliptic-Curve ElGamal Specification (2026)

This document specifies the wire format, cryptographic algorithms, and proof transcripts for Helios elections using elliptic-curve exponential ElGamal (`2026/p384/Election` and `2026/p521/Election`).

Python (`helios/crypto/ec.py`) and TypeScript (`helios-ec-crypto/`) implementations MUST agree byte for byte on every encoding, transcript, challenge scalar, and object hash defined below.

## 1. Curves and Parameters

| Curve Name | Datatype Prefix | NIST / SEC2 | Field Prime Bit Length | Coordinate / Scalar Bytes | Compressed Point Bytes | Hash Function `H` |
|------------|-----------------|-------------|------------------------|---------------------------|------------------------|-------------------|
| `P-384` | `2026/p384` | secp384r1 (FIPS 186-4) | 384 | 48 | 49 | SHA-384 |
| `P-521` | `2026/p521` | secp521r1 (FIPS 186-4) | 521 | 66 | 67 | SHA-512 |

Both curves have cofactor `h = 1`, prime order `n`, and field prime `p ≡ 3 (mod 4)`. Let `G` denote the standard base point and `O` denote the identity element (point at infinity).

## 2. Canonical Encodings

### 2.1 Base64url

All binary points and scalars are encoded in JSON as unpadded URL-safe Base64 (RFC 4648 Section 5, alphabet `A-Z`, `a-z`, `0-9`, `-`, `_`, no `=` padding).

Decoders MUST enforce canonical encoding:
1. Input MUST be a string containing only `[A-Za-z0-9_-]`.
2. Length MUST equal the exact expected character length for the byte width.
3. Re-encoding the decoded bytes with unpadded base64url MUST equal the input string (rejects non-zero trailing bits).

### 2.2 Points

- **Identity `O`**: raw byte `0x00` (1 byte), encoded as `"AA"` (2 characters). No other encoding decodes to `O`.
- **Non-identity point `(x, y)`**: SEC1 compressed bytes `prefix || big_endian(x, coord_len)`, where `prefix = 0x02 | (y & 1)`.
  - `P-384`: 49 bytes → 66 base64url characters.
  - `P-521`: 67 bytes → 90 base64url characters.

Decoders MUST validate:
1. If input is `"AA"`, return `O`.
2. Otherwise decode canonical base64url of exact compressed byte length (`coord_len + 1`).
3. First byte MUST be `0x02` or `0x03`.
4. `x = int_from_big_endian(bytes[1:])` MUST satisfy `0 <= x < p`.
5. `rhs = (x^3 - 3x + b) mod p`; `y = rhs^((p + 1) / 4) mod p` MUST satisfy `y^2 ≡ rhs (mod p)` and `y != 0`.
6. If `(y & 1) != (bytes[0] & 1)`, set `y = p - y`.

### 2.3 Scalars

- Big-endian fixed-width unsigned integer in `[0, n)`:
  - `P-384`: 48 bytes → 64 base64url characters.
  - `P-521`: 66 bytes → 88 base64url characters.
- Decoders MUST reject values `>= n` and non-canonical encodings.

## 3. JSON Wire Format

All JSON keys match the legacy Helios schema except for the leaf encodings, `curve` fields, and compact proofs:

- **Election**: includes `"curve": "P-384"` or `"P-521"` alongside the standard election fields.
- **Public Key**: `{"curve": "<curve>", "y": "<point>"}` (`y` MUST NOT be `O`).
- **Secret Key**: `{"public_key": <public_key>, "x": "<scalar>"}` (`x` in `[1, n - 1]`).
- **Ciphertext**: `{"alpha": "<point>", "beta": "<point>"}`.
- **Proof** (Chaum-Pedersen, disjunctive sub-proof, and key PoK):
  `{"challenge": "<scalar>", "commitment": "", "response": "<scalar>"}`
  - `"commitment"` MUST be present and MUST be the empty string `""`. Any missing or non-empty value is rejected.
- **Disjunctive Proof**: JSON array of Proof objects, ordered by ascending candidate plaintext value.
- **Decryption Factors**: 2D array `[question][answer]` of encoded points (`<point>`).
- **Decryption Proofs**: 2D array `[question][answer]` of Proof objects.

### Object Hashes

All object hashes are unpadded standard base64 of SHA-256 (matching legacy `hash_b64`, i.e., `base64(SHA-256(s))[:-1]`, 43 characters):

- **Election hash**: `hash_b64` of the server's raw election JSON string (sorted keys, Python `json.dumps(d, sort_keys=True)` spacing `", "` and `": "`).
- **Public key hash (`public_key_hash`)**: `hash_b64` of sorted-key JSON with Python spacing (`{"curve": "P-384", "y": "..."}`), which matches both Python `utils.to_json` and browser `jQuery.toJSON`.
- **Ballot tracker (`vote_hash`)**: `hash_b64` of compact sorted-key JSON (`JSON.stringify` / `json.dumps(d, sort_keys=True, separators=(',', ':'))`) of the ballot without randomness, used identically for cast ballots, audited ballots (`AuditedBallot.vote_hash`), and single-ballot verification.

## 4. ElGamal Operations

- **Key generation**: sample `x` uniformly from `[1, n - 1]`, set `Y = x·G`.
- **Key combination**: `Y_combined = Y_1 + Y_2 + ... + Y_k`. MUST NOT be `O`.
- **Encryption** of small integer `m`: sample `r` uniformly from `[1, n - 1]`, set `alpha = r·G`, `beta = m·G + r·Y`.
  - For individual ballot choices, `alpha` MUST NOT be `O`.
- **Homomorphic addition**: `(alpha_1, beta_1) + (alpha_2, beta_2) = (alpha_1 + alpha_2, beta_1 + beta_2)`. Ciphertexts MUST share the same curve and public key.
- **Empty tally cell**: `(O, O)` (identity ciphertext).
- **Decryption factor** for trustee `i`: `D_i = x_i · alpha`.
- **Decryption combination**: `M = beta - sum_i(D_i)`. Tally count is `c` such that `c·G = M` for `0 <= c <= num_tallied`.

## 5. Strong Fiat-Shamir Transcripts & Compact Proofs

### 5.1 Transcript Framing

A transcript is a concatenation of length-prefixed frames:

```
frame(data) = uint32_be(len(data)) || data
```

- Strings are UTF-8 encoded bytes.
- Unsigned integers (`question_index`, `answer_index`, counts, candidate plaintexts `m`) are 4-byte big-endian (`uint32_be`).
- Points are their canonical raw bytes (`0x00` for `O`, compressed SEC1 otherwise).
- Challenge scalar: `int_from_big_endian(H(transcript)) mod n`.

### 5.2 Choice Disjunctive Proof (0 or 1)

Frames:
1. `"helios-ec-2026:choice-proof:v1"`
2. `curve`
3. `election_hash`, `uint32_be(question_index)`, `uint32_be(answer_index)`
4. `pk.y`, `alpha`, `beta`, `uint32_be(len(plaintexts))`, `[uint32_be(m) for m in plaintexts]`
5. `[A_i, B_i for i in 0..len(plaintexts)-1]`

Verification: for each sub-proof `(c_i, s_i)` with candidate `m_i`:
- `A_i = s_i·G - c_i·alpha`
- `B_i = s_i·Y - c_i·(beta - m_i·G)`
- Accept iff `sum(c_i) mod n == H(transcript) mod n`.

### 5.3 Question-Total Disjunctive Proof (`min..max`)

Frames:
1. `"helios-ec-2026:overall-proof:v1"`
2. `curve`
3. `election_hash`, `uint32_be(question_index)`
4. `pk.y`, `sum_alpha`, `sum_beta`, `uint32_be(len(plaintexts))`, `[uint32_be(m) for m in plaintexts]`
5. `[A_i, B_i for i in 0..len(plaintexts)-1]`

Verification: same recomputation as Section 5.2 over `sum_ciphertext = sum_j choice_j`.

### 5.4 Decryption Chaum-Pedersen Proof

Frames:
1. `"helios-ec-2026:decryption-proof:v1"`
2. `curve`
3. `election_hash`, `uint32_be(question_index)`, `uint32_be(answer_index)`
4. `trustee_pk.y`, `alpha`, `beta`, `dec_factor`
5. `A`, `B`

Verification:
- Reject if `alpha == O` and `dec_factor != O`.
- `A = s·G - c·Y`
- `B = s·alpha - c·D`
- Accept iff `c == H(transcript) mod n`.

### 5.5 Trustee Key-Knowledge Proof (Schnorr)

Frames:
1. `"helios-ec-2026:key-proof:v1"`
2. `curve`
3. `election_uuid`, `trustee_uuid`
4. `trustee_pk.y`
5. `A`

Verification:
- Reject if `trustee_pk.y == O`.
- `A = s·G - c·Y`
- Accept iff `c == H(transcript) mod n`.

## 6. Indistinguishability Rules

For disjunctive proofs:
- Real branch nonce `w`, all simulated challenges `c_j`, and all simulated responses `s_j` MUST be drawn from one uniform sampler over `[0, n)`.
- Every proof uses a fresh nonce.
- Sub-proofs are ordered by ascending candidate plaintext (`0, 1` or `min, ..., max`).
- All scalars are fixed-width canonical base64url in `[0, n)` and commitments are omitted (`""`).

## 7. Phase B Benchmarks and Go/No-Go

Measured on this host (Python 3.13 + pycryptodome 3.23; Node 22 + `@noble/curves` 1.9.7):

| Metric | P-384 | P-521 |
|--------|-------|-------|
| Python strict compressed point decode | 0.271 ms / point | 0.493 ms / point |
| Python in-place point addition (`_TallyCellAccumulator`) | 0.0039 ms / point | 0.0040 ms / point |
| Projected tally of 100,000 ballots × 20 choices (4,000,000 points): decode | ~18.1 min | ~32.9 min |
| Projected tally of 100,000 ballots × 20 choices (4,000,000 points): add | ~15.5 s | ~16.2 s |
| TypeScript (`@noble/curves`) scalar multiplication | 0.83 ms | 1.47 ms |
| Classic-script IIFE bundle (`ec-crypto.js`) size | ~71 KB (both curves) | ~71 KB (both curves) |
| Classic Web Worker (`importScripts`) with legacy `jscrypto/bigint.js` loaded first | PASS | PASS |

**Go/No-Go: GO.** Projected 100,000-ballot tally times above are extrapolated from measured per-point decode and in-place addition timings; tallying runs as a background task and completes within practical limits using compressed points. Browser scalar multiplication runs in under 1 ms on P-384 and ~1.5 ms on P-521 inside classic Web Workers without disturbing legacy `jscrypto`.

