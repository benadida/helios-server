# Elliptic-Curve ElGamal Migration Design

## Summary

Helios historically encrypted and tallied votes with exponential ElGamal in a 2048-bit integer group (256-bit subgroup, ~112-bit security) and SHA-1 weak Fiat-Shamir proofs. This change adds a second, curve-agnostic elliptic-curve exponential ElGamal scheme supporting **NIST P-384** (default) and **NIST P-521**, selected per election via the existing `Election.datatype` column (`2026/p384/Election`, `2026/p521/Election`).

Existing and in-flight integer-group elections (`legacy/Election`) keep their stored rows, server code, and legacy `jscrypto` browser files untouched.

- **Wire format, proof transcripts, and benchmarks:** specified authoritatively in [`docs/ec-elgamal-spec.md`](../ec-elgamal-spec.md).
- **SQL data model:** **zero schema migrations** (no new or altered tables, columns, or indexes, and no rewrite of legacy rows).
- **Protecting already-cast legacy ballots:** shipped separately in `docs/design-plans/2026-12-30-ballot-lifecycle.md` (PR #582).
- **Out of scope:** threshold decryption, mixnets, post-quantum schemes, rewriting legacy `jscrypto`, and local browser timing-attack resistance (only the published record must be indistinguishable).

## Homomorphic Properties Required

Helios relies on seven algebraic properties, all of which carry over directly to any prime-order curve with hard DDH (additive notation `r·G` replacing `g^r mod p`):

| Property | Where Helios uses it | Integer group | Elliptic curve |
|---|---|---|---|
| Additive homomorphism | Per-question sum (`min..max`) and election tally | `(α1·α2, β1·β2) mod p` | `(α1 + α2, β1 + β2)` |
| Additive randomness | Proving the per-question sum | `r1 + r2 mod q` | `r1 + r2 mod n` |
| Exponential encoding | 0/1 choice encryption | `g^m` (`g^0 = 1`) | `m·G` (`0·G = O`) |
| Key homomorphism | Combined trustee public key (all trustees required) | `y1·y2 mod p` | `Y1 + Y2` (`!= O`) |
| Linear decryption | Partial decryption factors & combination | `β · Π D_i^-1` | `β − Σ D_i`, `D_i = x_i·α` |
| Small discrete log | Tally count lookup (`0..num_tallied`) & verification | Walk `g^0, g^1, …` | Walk `0·G, 1·G, …` |
| Sigma-protocol structure | 0/1, `min..max`, decryption, and key-knowledge proofs | Chaum-Pedersen / CDS | Same, compact + strong FS |

Not needed and not implemented: hash-to-curve (Fiat-Shamir outputs are scalars, not curve points), ciphertext re-randomization, pairings, and threshold sharing.

## Key Design Decisions

- **Scheme selection (`settings.py`):** `HELIOS_DEFAULT_ELECTION_DATATYPE` (`legacy/Election`, `2026/p384/Election`, or `2026/p521/Election`; validated at startup, defaulting to `2026/p384/Election`). Applied in election creation and election copy views; the model field's own `default=` stays `legacy/Election` so Django generates no migration. Set `HELIOS_DEFAULT_ELECTION_DATATYPE=legacy/Election` during staging if you want to validate staging elections before flipping production.
- **Immutability:** `Election.datatype` is fixed at creation and rejected on `save()` if modified. Cross-scheme and cross-curve trustee keys, ballots, and decryptions are rejected cleanly (HTTP 400).
- **Compact proofs & base64url encoding:** SEC1 compressed points and fixed-width scalars in canonical unpadded base64url, with `"commitment": ""` on every curve proof (commitments recomputed during verification). One P-384 answer choice + 0/1 proof shrinks from ~4,010 characters to **388 characters**.
- **Strong Fiat-Shamir:** SHA-384 (P-384) / SHA-512 (P-521) over length-prefixed frames binding domain tag, curve, statement, commitments, and context (`election_hash`, `question_index`, `answer_index` for ballot/decryption proofs; `election_uuid`, `trustee_uuid` for pre-freeze trustee key proofs). Ballot copying across identical positions remains an accepted Helios property (proofs cannot bind voter identity before authentication); moving proofs across elections, questions, or answers is rejected.
- **Indistinguishability:** real nonce, simulated challenges, and simulated responses all draw from one uniform sampler over `[0, n)` (critical on P-521 where SHA-512 is 512 bits vs. 521-bit `n`), with sub-proofs ordered by ascending plaintext value.

## Server Architecture

- **Core crypto (`helios/crypto/ec.py`):** built over pycryptodome's `Crypto.PublicKey.ECC` + `secrets.randbelow` (no new Python dependency), with Helios's own strict canonical point/scalar codec (handling identity `0x00` / `"AA"` and rejecting non-canonical P-521 `x + p` encodings that pycryptodome accepts). Uses lazy affine coordinates and `_TallyCellAccumulator` for fast in-place tally accumulation (~0.004 ms/add, ~0.27 ms/decode on P-384).
- **Generated datatype families (`helios/datatypes/factory.py`, `helios/datatypes/2026/{p384,p521}.py`):** each curve gets distinct serializer classes with `USE_JSON_LD = False`, curve-bound point/scalar types, and proper zero-scalar handling. `EncryptedVote` and `Tally` carry their stamped datatype.
- **Lazy instance-aware ORM field (`helios/datatypes/djangofield.py`):** the ten crypto `LDObjectField` columns load as raw JSON markers and deserialize on first attribute access using the row's datatype via a data descriptor (`__get__`/`__set__`). Untouched legacy rows save back byte-for-byte unchanged, and scheme mismatches on save (including nested lists) raise errors. Listing helpers attach/load elections so query counts stay O(1).
- **Scheme-neutral workflows & views (`helios/workflows/homomorphic.py`, `helios/models.py`, `helios/views.py`, `helios_trustee_decrypt`):** tally cells initialize to identity ciphertexts (supporting zero-ballot elections), `freeze()` rejects an identity combined key, and ballot/audited-ballot endpoints validate shape before decoding points to prevent CPU DoS.

## Browser Architecture

- **Zero edits to legacy `jscrypto`:** `heliosbooth/js/jscrypto/*`, `heliosverifier/js/jscrypto/*`, `helios/media/helios/jscrypto/*`, and `heliosbooth/js/20160507-helios-booth-compressed.js` remain byte-identical to `master`.
- **Shared TypeScript library (`helios-ec-crypto/`):** implements the `HELIOS.*` interface using native `BigInt`, `@noble/curves`, and `crypto.getRandomValues`, returning wrapper objects with `toJSONObject()` (safe under legacy `jQuery.toJSON`, which turns bare `BigInt` into `{}`).
- **Classic-script bundle (`ec-crypto.js`, ~72 KB):** built via `esbuild` with `define: { BigInt: '__nativeBigInt' }` and a `(0n).constructor` banner so legacy `jscrypto/bigint.js` (which defines global `var BigInt = BigInteger`) cannot clobber native `BigInt`. Committed to `helios/media/helios/`, `heliosbooth/js/`, and `heliosverifier/js/` and verified against drift in CI.
- **Six loading points & worker isolation:** `vote.html`, `boothworker-single.js`, `verifierworker.js`, `single-ballot-verify.html`, `verify.html`, and `cryptobase.html` (trustee pages). Each page dispatches on the election's `curve` field (valid even pre-freeze when `public_key` is null). Web workers wrap `importScripts("js/ec-crypto.js")` in `try/catch` so legacy elections survive even in pre-`BigInt` browsers.
- **Verifier hardening:** `verify.html` checks `verifyProofs` return values, election UUID/hash matching against the fetched election, and async errors; `single-ballot-verify.html` validates audit-trail `answer` indices strictly.

## Verification & Rollout

- **Python (`uv run python manage.py test`):** 373 tests passing (`helios/test_ec_crypto.py` + full existing suite, including NIST vectors, statistical indistinguishability, cross-scheme rejections, and `makemigrations --check --dry-run`).
- **TypeScript (`helios-ec-crypto/`):** `tsc --noEmit`, `npm run build`, `npm test` (10 suites including bidirectional Python↔TS vectors, real load-order tests with legacy `bigint.js`, worker isolation, and forged-ballot rejections), plus CI bundle-drift check in `.github/workflows/ci.yml`.
- **Browser E2E (`e2e/`):** repeatable Playwright suite via Dev Login covering full election lifecycles on both P-384 and P-521 (create, browser trustee keygen/check-sk/decrypt, booth encryption in worker, spoil & audit, single-ballot verify, cast, tally, and `verify.html`).

## Risks

- **Tally decoding time:** decompressing 4M stored points (100,000 ballots × 20 choices) projects to ~18 min on P-384 and ~33 min on P-521 (background worker). Acceptable for current election sizes; parallel decoding is a straightforward future optimization if needed.
- **Post-quantum:** NIST elliptic curves raise classical security and shrink ballots, but do not resist a future cryptographically relevant quantum computer.
- **No data rollback:** once a curve election exists in the database, code supporting `2026/*` datatypes must stay deployed (though `HELIOS_DEFAULT_ELECTION_DATATYPE` can be flipped back to `legacy/Election` for new elections at any time).
