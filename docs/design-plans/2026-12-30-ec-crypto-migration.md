# Elliptic-Curve ElGamal Migration Design

## Summary

Helios encrypts and tallies votes with exponential ElGamal in a 2048-bit integer group with a 256-bit subgroup (about 112-bit security) and SHA-1 Fiat-Shamir proofs. This design adds a second scheme, exponential ElGamal over a NIST prime-order curve, for new elections. P-384 is the default and P-521 is supported. Existing and in-flight elections stay on the integer scheme, with their server code, browser code and stored data untouched.

The scheme and curve of an election are named by its existing `Election.datatype` value, which the datatypes layer already uses to pick serializers. Ballot and tally structure do not change, because every homomorphic property Helios uses carries over to a prime-order curve. What changes is the group, the encoding of group elements (base64url, with compact proofs, about a tenth of today's size), and the proof transcripts (SHA-384/512 with strong Fiat-Shamir).

**SQL data model: no change.** This plan needs no new or altered column, table or index, no Django migration, and no rewrite of existing rows. See "SQL data model" below for the conditions that keep it that way.

Protecting ballots that have already been cast is a separate plan: `2026-12-30-ballot-lifecycle.md`.

## Definition of Done

- New elections can run end to end on P-384 or P-521: create, add trustees, freeze, vote in the existing booth UI, audit, tally, decrypt, verify.
- Integer-group elections behave exactly as before, on the server and in the browser.
- Python and TypeScript implementations agree byte for byte on encodings and proof transcripts.
- No SQL schema change.

**Out of scope:** threshold decryption, mixnets, post-quantum schemes, any rewrite of the legacy integer code or its JavaScript, and resistance to timing attacks on the voter's device.

## Open decisions

These are settled provisionally in this document; each can be reversed before Phase B fixes the spec.

1. **`"commitment": ""` or no key.** The plan keeps `commitment` as an empty string, as requested. Dropping the key would be simpler and safer: in JavaScript, reading `.A` from an empty string yields `undefined` silently, while reading it from a missing key throws.
2. **How P-521 is chosen.** By the server's default-datatype setting only. There is no per-election choice in the creation form. Supporting it per election later means adding one form field.
3. **Copying an election.** A copy takes the server's current default scheme, not the original's, so organizations that copy last year's election move to the curve when the default flips. Today's code copies the datatype.

## Acceptance Criteria

Each group is tagged with the phase that must pass it.

**ec-crypto-migration.AC1: Homomorphic properties hold on the curve** (Phase B, except AC1.3 and AC1.4 in Phase C)
- AC1.1: For random `m1, m2, r1, r2`, `Enc(m1; r1) + Enc(m2; r2)` equals `Enc(m1 + m2; r1 + r2 mod n)`, on both curves.
- AC1.2: With k trustee keys summed, a ciphertext decrypts correctly from all k decryption factors and incorrectly from any k − 1 of them.
- AC1.3: A tally of N ballots decrypts to the correct count for every answer, for counts 0, 1 and N.
- AC1.4: An empty tally (zero ballots) serializes, decrypts to 0 for every answer, and verifies.
- AC1.5 (failure): Adding ciphertexts under different public keys or different curves raises an error.

**ec-crypto-migration.AC2: Proofs are sound and reveal nothing about the choice** (Phase B, except AC2.2 in Phase C)
- AC2.1: Honest ballots, decryption factors and trustee key proofs verify.
- AC2.2 (failure): A ballot whose choice encrypts 2, whose question total falls outside `min..max`, or whose counts of choices, proofs and sub-proofs do not match the question, is rejected.
- AC2.3 (failure): A valid proof replayed against a different public key, ciphertext, election, question index, answer index or (for key proofs) trustee is rejected.
- AC2.4 (failure): A proof whose challenges do not sum to the transcript hash mod `n` is rejected.
- AC2.5 (failure): A decryption factor that is not `x_i · alpha` is rejected.
- AC2.6: Every curve proof serializes with `"commitment": ""` and verifies by recomputing its commitments; any other `commitment` value, or a missing one, is rejected.
- AC2.7: For a fixed choice, proofs generated with the real branch at each position have identical structure and field widths, and the top 8 bits of each sub-proof's challenge and response, over 2,000 runs, show no dependence on the position.

**ec-crypto-migration.AC3: Inputs are validated** (Phase B)
- AC3.1 (failure): Rejected at decoding: an off-curve point, a point of the wrong curve or length, an x coordinate not below the field prime, a scalar outside `[0, n)`, and base64 that is padded, in the standard alphabet, of the wrong length or otherwise non-canonical.
- AC3.2 (failure): The identity is rejected as a trustee key, as a combined election key, and as the `alpha` of a ballot choice.
- AC3.3: The identity encodes and decodes as itself, and no other encoding decodes to it.

**ec-crypto-migration.AC4: Python and TypeScript agree** (Phase D)
- AC4.1: Test vectors generated by Python (keys, ballots, proofs, decryption factors, tally) verify in TypeScript, and the reverse, on both curves, including the AC3 rejection cases.
- AC4.2: Both produce byte-identical point and scalar encodings and proof transcripts. Object hashes (ballot tracker, key hash) match under the one JSON form the spec names for each.
- AC4.3: A P-384 ballot choice with its proof carries no more than 388 characters of encoded values.

**ec-crypto-migration.AC5: Legacy elections are unaffected** (Phase A, rechecked in Phases C and E)
- AC5.1: The existing test suite (344 tests on master) passes, changed only where a test must name the integer scheme explicitly.
- AC5.2: Every stored crypto field of a `legacy/…` election loads to the same object, and an untouched field saves back the same bytes, as before the change.
- AC5.3: `makemigrations --check` reports no changes.
- AC5.4: The files `heliosbooth/js/jscrypto/*`, `heliosverifier/js/jscrypto/*`, `helios/media/helios/jscrypto/*` and the booth's minified bundle are byte-identical to master.
- AC5.5: Listing an election's trustees, voters or cast votes issues a number of queries that does not grow with the number of rows.

**ec-crypto-migration.AC6: A full election runs on the curve** (Phase C for AC6.2 and AC6.3, Phase E for AC6.1)
- AC6.1: Create, add trustees (server-held and browser-generated keys), freeze, vote in the existing booth UI, audit a ballot, tally, decrypt, and verify with the election verifier, on both curves.
- AC6.2: An election's scheme and curve are fixed at creation, known before any trustee key exists, and cannot be changed; a trustee key, ballot or decryption on another scheme or curve is rejected.
- AC6.3: New elections take the scheme named by a server setting, which defaults to the integer group until Phase E flips it.

## Glossary

- **Exponential ElGamal**: ElGamal where the vote `m` is encrypted as "generator to the `m`", so that combining ciphertexts adds the votes.
- **P-384 / P-521**: NIST prime-order curves (cofactor 1), roughly 192-bit and 256-bit security. "P-512" is not a NIST curve.
- **`G`, `n`**: the curve's base point and its prime order. `n` plays the role of today's `q`.
- **Identity**: the group's neutral element, the "point at infinity". Plays the role of the integer 1 today.
- **Chaum-Pedersen proof**: proof that two pairs of group elements share one secret exponent.
- **Disjunctive proof**: OR-composition of Chaum-Pedersen proofs showing a ciphertext encrypts one of a list of values without revealing which.
- **Strong Fiat-Shamir**: making a proof non-interactive by hashing the statement and context as well as the prover's commitments. Today's code hashes the commitments only, which has published attacks.
- **Compact proof**: a proof sent as challenge and response only; the verifier recomputes the commitments.
- **base64url**: base64 with `-` and `_` in place of `+` and `/`, here without padding.
- **Datatype family**: a module under `helios/datatypes/` whose classes define how each object is serialized. `Election.datatype` names the family.

## Scheme

### Homomorphic properties Helios needs

These are the only algebraic properties the system uses. Each holds in any prime-order group where decisional Diffie-Hellman is hard. Today's code writes the group multiplicatively (`g^r mod p`); the curve is written additively (`r·G`).

| # | Property | Where Helios uses it | Today | On the curve |
|---|----------|----------------------|-------|--------------|
| 1 | **Additive homomorphism.** Combining two ciphertexts yields an encryption of the sum of the votes, under the sum of the randomness. | Per ballot: summing a question's choices for the `min..max` proof. Tally: summing each answer across ballots. | `(α1·α2, β1·β2) mod p` | `(α1 + α2, β1 + β2)` |
| 2 | **Additive randomness.** The voter knows the randomness of the per-question sum. | Generating the `min..max` proof. | sum mod `q` | sum mod `n` |
| 3 | **Exponential encoding.** | Every choice encrypts 0 or 1. | `g^m`, with `g^0 = 1` | `m·G`, with `0·G` = identity |
| 4 | **Key homomorphism.** The election key is the combination of the trustee keys; nobody holds its secret. | Election key; joint decryption, all trustees required. | `y1·y2 mod p` | `Y1 + Y2` |
| 5 | **Decryption is linear in the secret.** | Decryption factors and their combination. | `β · Π D_i^-1` | `β − Σ D_i`, `D_i = x_i·α` |
| 6 | **Small discrete log.** The decrypted tally is generator-to-the-count, and the count is at most the number of ballots. | Table lookup at tally time; the verifier checks by computing `count·G`. | walk `g^0, g^1, …` | walk `0·G, 1·G, …` |
| 7 | **Sigma-protocol structure.** Prime order and a cheap inverse, so proofs can be made, simulated and OR-composed, with challenges summing mod the order. | 0/1 proof per choice, `min..max` proof per question, decryption proofs, trustee key proofs. | Chaum-Pedersen, CDS | same protocols |

Not needed, and not built:
- **Encoding messages as group elements** (hash-to-curve). Fiat-Shamir challenges are scalars: points go into the hash as bytes and the output is read as an integer. The legacy `encode_message` path assumes `p = 2q + 1`, which is false for the deployed parameters, and nothing calls it.
- **Re-randomization.** The integer code has it; nothing in the voting flow uses it.
- **Multiplicative homomorphism, pairings, threshold sharing.**

### Wire format

Object keys are the same as today's. The leaf encodings, the public key, and the proof's `commitment` change.

- **Point**: SEC1 compressed bytes, base64url without padding: 66 characters for P-384 (49 bytes), 90 for P-521 (67 bytes).
- **Identity**: the single byte `0x00`, encoded `AA`. It is handled by Helios's own codec, because pycryptodome rejects that encoding and, asked to export the identity, emits bytes that decode to a different, real point.
- **Scalar**: fixed-width big-endian bytes, base64url: 64 characters for P-384 (48 bytes), 88 for P-521 (66 bytes).
- **Canonical decoding**, done by Helios's codec in both languages and not delegated to the curve library: exact length; canonical unpadded base64url; first byte `00`, `02` or `03`; x coordinate below the field prime (pycryptodome accepts `x + p` on P-521, which would give a point two encodings); point on the curve; scalars below `n`.
- **Public key**: `{"curve": "P-384", "y": <point>}`. The curve must match the election's.
- **Ciphertext**: `{"alpha": <point>, "beta": <point>}`.
- **Proof**: `{"commitment": "", "challenge": <scalar>, "response": <scalar>}`, for Chaum-Pedersen proofs, each sub-proof of a disjunctive proof, and trustee key proofs.
- **Election**: the curve-format election JSON has a `curve` field. Browser code picks the scheme from it, not from the public key, which is null before freeze.
- **Identity rules**: rejected as a trustee key, as the combined election key (checked once, after all keys are summed), and as the `alpha` of an individual ballot choice. Allowed in per-question sums, tallies and decryption factors. Tally cells start as the identity ciphertext, so an election with no ballots has a well-defined tally.
- **Scalar ranges**: secret keys and encryption randomness are drawn from `[1, n − 1]`; nonces, challenges and responses from `[0, n)`.

Size of one answer choice with its 0/1 proof, counting encoded values only:

| Format | Group element | Scalar | One choice |
|--------|---------------|--------|------------|
| Today: 2048-bit group, decimal strings | about 617 | about 77 | about 4,010 |
| P-384 | 66 | 64 | 388 |
| P-521 | 90 | 88 | 532 |

### Proof transcripts

Every challenge is `H(transcript) mod n`, with `H` = SHA-384 for P-384 and SHA-512 for P-521. The transcript is a length-prefixed concatenation of:

1. a domain tag naming the proof kind and format version;
2. the curve name;
3. the context. Every proof made after freeze binds the election hash and its position in the ballot or tally:
   - choice proof: election hash, question index, answer index;
   - question-total proof: election hash and question index. It covers the whole question, so it has no answer index; its own domain tag keeps it apart from choice proofs;
   - decryption proof: election hash, question index, answer index;
   - trustee key proof: election UUID and trustee UUID. This is the one proof made before freeze, when the election hash does not exist yet (it covers the combined key and freeze time), and it concerns no question or answer.

   A proof therefore verifies only in the election, question and answer position it was made for.
4. the statement: public key, ciphertext (`alpha` and `beta`), and the list of candidate plaintexts; or trustee key, ciphertext and decryption factor; or trustee key;
5. all commitments.

On P-521 the hash is 512 bits and `n` is 521, so challenges cover a 2^-9 fraction of the range. That is sound, with a 2^-512 chance of a forged proof.

**Verifying a compact proof.** The verifier recomputes the commitments and checks the hash:

- Chaum-Pedersen, for secret `x` with `P = x·G1` and `Q = x·G2`: `A = response·G1 − challenge·P`, `B = response·G2 − challenge·Q`; accept when `challenge = H(…, A, B) mod n`.
- Disjunctive: recompute `A_i`, `B_i` for every sub-proof; accept when the sub-proof challenges sum, mod `n`, to `H(…, all A_i, B_i) mod n`.
- Key knowledge, for `Y = x·G`: `A = response·G − challenge·Y`; accept when `challenge = H(…, A) mod n`.

These are the scalar multiplications today's verifier already does, so verification time is unchanged. Compact proofs are sound only with the strong transcript; the integer scheme keeps sending commitments.

**Keeping the real branch indistinguishable.** A disjunctive proof must not reveal which sub-proof is real, since that is the vote. The published record is what must be indistinguishable; timing on the voter's device is out of scope.

- The real branch's nonce and every simulated branch's challenge and response come from one sampler, uniform over all of `[0, n)`. With that, the set of (challenge, response) pairs has the same joint distribution whichever branch is real. A sampler that cannot reach part of the range breaks this: a value there could only be the real branch.
- A fresh nonce per proof.
- Sub-proofs are listed by candidate plaintext, never real-first.
- Challenges and responses are reduced into `[0, n)` and written at fixed width.
- No commitments are sent, so nothing in the encoding differs per branch.

**Where the context comes from.**
- The booth computes the election hash from the raw election JSON, as today. Ballot building and verification take the hash and the question and answer indices as explicit parameters.
- Verifiers use the hash of the election they fetched, never the `election_hash` field inside the ballot.
- The trustee decryption page is given the election hash by the server; it cannot recompute it from the parsed object it receives.
- The key generator page is given the election and trustee UUIDs, which its view already has.
- On the server, the hash used in a transcript is computed fresh, not read from the cached serializer object: an `Election` instance caches its serialized form, and a hash read before `freeze()` sets `frozen_at` and `public_key` would be stale.

## Server design

### Scheme selection

`Election.datatype` names the scheme and curve: `legacy/Election` for the integer group, `2026/p384/Election` and `2026/p521/Election` for the curves. It is set when the election is created and never changes, so the curve is known before any key exists. `Voter`, `CastVote` and `Trustee` already derive their datatype from it.

A server setting names the datatype for new elections. The view that creates an election applies it; the model field's own default stays `legacy/Election`. Copying an election uses the setting too.

### Datatype families

The datatypes layer resolves nested types by absolute name (`'legacy/EGCiphertext'`) and records the datatype on the class object it returns, so two curves cannot share serializer classes. A small factory builds a complete, distinct set of classes for one curve, with every nested type name carrying that curve's prefix and its point and scalar types bound to the curve. Each curve's module is a call to the factory.

Requirements on the generated classes:
- `USE_JSON_LD` off, as `LegacyObject` has it; otherwise `#` and `a` keys appear in served JSON.
- `toDict` overridden wherever a class has no structured fields; the base version reads `wrapped_obj.alias`.
- The scalar type treats `0` as a value; `core/BigInteger` serializes it as null.
- The crypto objects they wrap carry their curve, set when the object is built, since the layer constructs wrapped objects with no arguments.

`EncryptedVote` and `Tally` hard-code `legacy/EncryptedVote` and `legacy/Tally` as their datatype and serialize themselves through it. They hold no reference to an election at that point, so they are stamped with their datatype when created: on load from the database, on parsing a submitted ballot, and in `fromElectionAndAnswers` and `Tally(election=…)`.

The existing `2011/01` family is a five-class stub used by one test; no second family has run end to end before.

### Stored fields

Thirteen model fields hold serialized objects. Ten carry crypto and must follow the election's scheme:

- `Election.public_key`, `private_key`, `encrypted_tally`
- `Voter.vote`, `CastVote.vote`
- `Trustee.public_key`, `secret_key`, `pok`, `decryption_factors`, `decryption_proofs`

`Election.questions`, `eligibility` and `result` are plain JSON and keep their current fixed types.

Today each of the ten names a `legacy/…` type directly. Instead, its type comes from the family named by the row's datatype. Types for fields the family already serializes (`public_key`, `pok`, `vote`, and so on) are read from the family's existing declarations. Types for fields that are stored but never served go in a separate per-family map, not in `STRUCTURED_FIELDS`, which is loaded eagerly whenever an object is serialized.

Django deserializes a column before the row object exists, so the field cannot ask the row for its datatype at that point. The mechanism, prototyped against Django 5.2 during review:

- Loading a row leaves each of the ten fields as a marked raw-JSON string under the field's own attribute name.
- A data descriptor (it needs both `__get__` and `__set__`; Django writes loaded values past a descriptor that only has `__get__`) resolves the marker on first read using the instance's datatype, and caches the result.
- Saving an untouched field writes the original string back byte for byte. Saving a resolved object serializes it from the object's own stamped scheme, and fails if that disagrees with the row's datatype.
- Paths that have a value but no row (`QuerySet.update`, `bulk_update`, fixture loading, `filter` on the field) work for raw strings and for objects that carry their scheme, and raise otherwise. Today's code only passes `None` there.

Resolving needs the row's election. `Trustee.get_by_election`, `Voter.get_by_election` and `CastVote.get_by_voter` would cost a query per row; they load the election with the rows. The tally loop already reaches voters through the election.

### SQL data model

No schema change. Confirmed during review:

- `Election.datatype` is `CharField(max_length=250)`; the new names are 18 characters. Derived names are never stored.
- All thirteen serialized-object columns are unbounded text.
- No base64url value passes through a length-limited column. The hash columns (`vote_hash`, `public_key_hash`, `vote_tinyhash`) keep holding 43-character SHA-256 digests.
- `LDObjectField` does not record its type hint in migrations, so changing how types are resolved generates none.

Conditions that keep it at zero:
- The `default=` of `Election.datatype` is not changed and no `choices=` is added; the default for new elections is applied in the view.
- `LDObjectField` keeps accepting a `type_hint` argument.
- The tally is not accumulated incrementally as votes arrive, which would need new stored state.

What does change is the content of existing text columns, for curve elections only: they hold the new encodings. Rows of legacy elections are not rewritten.

### Entry points that name the integer group

Each needs to act on the election's scheme:

- `helios/views.py`: `ELGAMAL_PARAMS` use in election creation, adding the Helios trustee, the key generator page, and election copy. The global `/helios/elections/params` endpoint takes no election; it keeps returning the integer parameters and is not used for curve elections.
- `Election.generate_trustee`, `Election.helios_trustee_decrypt`, `Trustee.verify_decryption_proofs` (which loads the tally without its election and must supply the hash), and the `helios_trustee_decrypt` command.
- `Election.freeze`: reject an identity combined key.
- Casting: `one_election_cast_confirm` and `post_audited_ballot` parse with hard-coded legacy types. The audited-ballot hash is taken over the ballot without its randomness. A malformed curve ballot must produce a clean rejection, not a server error.
- Trustee key upload and decryption upload.
- `helios/workflows/homomorphic.py`: the challenge generators, `random.mpz_lt(pk.q)`, `% pk.q`, `int(decryption_factors[…])`, building the plaintext list from `pk.g` and `pk.p`, the discrete log table, and integer `0` as the initial tally cell. These move behind the key and ciphertext classes so the workflow is scheme-neutral.
- `helios/datatypes/legacy.py`: `includeRandomness` and `CastVote.short` name `legacy/…` types.
- Tests that build legacy ballots or assert the legacy parameters name the integer scheme explicitly.

### Curve arithmetic

A thin layer over pycryptodome's `Crypto.PublicKey.ECC`, plus Helios's own point codec. No new Python dependency. Scalars come from `secrets.randbelow`.

## Browser design

The legacy JavaScript is not edited. The files under `jscrypto/` in `heliosbooth/`, `heliosverifier/` and `helios/media/helios/`, and the booth's minified bundle, stay as they are, so integer-group elections run exactly the code they run today.

- **One TypeScript library** implements the scheme with native `BigInt` and `@noble/curves` for point arithmetic. WebCrypto cannot be used; it exposes no point addition or scalar multiplication. Randomness is `crypto.getRandomValues`.
- **It presents the `HELIOS.*` interface the pages already call**: `Election.fromJSONString`, `EncryptedAnswer`, `EncryptedVote`, `Tally`, `Trustee`, and their serializers, plus the key and proof objects the trustee pages use. The booth and its workers use six of these entry points.
- **Each page picks the implementation after it loads the election**, from the election's `curve` field. The booth's screens, templates and flow are unchanged.
- **Built as one classic script**, loadable by `<script>` and by `importScripts`, by the library's own bundler. It is loaded in six places: `heliosbooth/vote.html`, `heliosbooth/boothworker-single.js`, `heliosbooth/verifierworker.js`, `heliosbooth/single-ballot-verify.html`, `heliosverifier/verify.html`, and `helios/templates/cryptobase.html` (shared by the trustee pages).
- **Values are wrapper objects with `toJSONObject()`**, never bare native `BigInt`: the pages serialize with `jQuery.toJSON`, which turns a native `BigInt` into `{}`. Keys serialize with the key order and spacing the server uses, because trustee pages compare a locally computed key hash with the server's.
- **Pages that compute with group internals directly need edits** for the curve path: `verify.html` (tally and combined key start from the integer `1`; `pk.g.modPow` to check counts), `trustee_check_sk.html` (`pk.g.modPow`), `trustee_decrypt_and_prove.html` (a leftover loop over `pk.g`, `pk.p`), and the booth's pre-freeze preview (a hard-coded integer key).
- **`verify.html` must use the result of proof verification.** Today it ignores the return value of `verifyProofs`, which returns false without calling back when a ballot has the wrong number of answers or choices, so such a ballot is skipped while the page still reports success. The curve path checks the return value, the ballot's election UUID, and the election hash. The same flaw exists for integer-group elections today and is worth fixing on its own.
- **Requires** browsers with native `BigInt` (2020 onward) for curve elections.

## Measurements

On this machine, pycryptodome 3.23:

| Operation | Integer group | P-384 | P-521 |
|-----------|---------------|-------|-------|
| Exponentiation / scalar multiplication | 2.87 ms | 1.55 ms | 2.13 ms |
| Point addition, in place | (modular multiply, about 0.01 ms) | 0.010 ms | 0.013 ms |
| Decode one compressed point | (parse an integer, negligible) | 0.69 ms | 0.91 ms |

- **Ballot verification gets faster.** A 0/1 choice proof costs 8 scalar multiplications on the curve against 14 exponentiations today.
- **Tallying gets slower, because of decoding.** Each stored point must be decompressed. For 100,000 ballots of 20 choices that is 4,000,000 points: about 46 minutes on P-384 and 61 on P-521, against about a minute today. Additions are about 40 seconds. Tallying runs as a background task.
- Browser performance is unmeasured.

## Existing patterns

**Followed:** `Election.datatype` selecting a family; families of `LDObject` classes wrapping plain crypto classes; the crypto classes' method names; the ballot JSON shape and SHA-256 base64 object hashes; the `HELIOS.*` browser interface and classic Web Workers; Django `TestCase` tests; settings via `get_from_env`.

**Changed:** stored field types come from the family, resolved on first read; curve families are generated by a factory; group elements in the new format are base64url, not decimal strings; proof challenges hash a structured transcript; browser crypto for curve elections is a built, tested package loaded beside the legacy scripts.

## Implementation Phases

### Phase A: Storage and datatype groundwork, on legacy data only
**Goal:** The stored-field mechanism and the family factory, proven with no new crypto.

**Components:**
- Field types resolved from the row's datatype for the ten crypto fields; `legacy/…` resolves to today's types.
- Datatype stamping on `EncryptedVote` and `Tally`.
- The three listing helpers loading the election with their rows.
- The family factory, exercised by generating a second copy of the legacy family under a test-only name.

**Dependencies:** None.

**Done when:** AC5.1, AC5.2, AC5.3 and AC5.5 pass.

### Phase B: Curve scheme in Python, and the format spec
**Goal:** The complete scheme, standalone, with a written spec both implementations are tested against.

**Components:**
- Curve layer and point codec; written spec of encodings and transcripts.
- Keys, encryption, ciphertext addition, key combination.
- Chaum-Pedersen, disjunctive, decryption and key proofs.
- Decryption from factors and discrete log lookup.
- Benchmark: load stored ballots, decode, add, at 100,000 ballots; and browser scalar multiplication with `@noble/curves`, including a check that its classic-script build loads through `importScripts`. Record a go/no-go on each.

**Dependencies:** None; can run alongside Phase A.

**Done when:** AC1.1, AC1.2, AC1.5, AC2.1, AC2.3 to AC2.7, and AC3.1 to AC3.3 pass on both curves; point arithmetic matches published NIST vectors.

### Phase C: Server integration
**Goal:** A curve election runs end to end in Python.

**Components:**
- Curve datatype families from the factory.
- Scheme-neutral `homomorphic.py`.
- All entry points listed above.
- Default-datatype setting, applied at creation and copy.

**Dependencies:** Phases A and B.

**Done when:** A Python-driven election (server trustee, ballots from `fromElectionAndAnswers`, tally, decrypt) passes on both curves; AC1.3, AC1.4, AC2.2, AC6.2 and AC6.3 pass; AC5.1 to AC5.3 still pass.

### Phase D: TypeScript library
**Goal:** A browser implementation interchangeable with the Python one.

**Components:**
- The library, its `HELIOS.*` interface, and the classic-script build.
- Shared test vectors, generated by each side and consumed by the other.
- A node step in CI to run them; CI has none today.

**Dependencies:** Phase B.

**Done when:** AC4.1 to AC4.3 pass on both curves; the bundle loads in a Web Worker.

### Phase E: Clients and rollout
**Goal:** Every browser surface handles curve elections, and they become the default.

**Components:**
- The six loading points and per-election implementation choice.
- Edits to `verify.html`, the trustee pages and the booth preview.
- A staging election per curve, voted, tallied and independently verified.
- Published technical description of the scheme.
- Default-datatype setting flipped to `2026/p384/Election`.

**Dependencies:** Phases C and D.

**Done when:** AC6.1 passes with both a server-held and a browser-generated trustee key; AC5.4 passes; a stored integer-group election still verifies.

## Risks

- **Tally time.** Point decoding makes a large tally tens of minutes. Phase B measures it and sets a limit. If it is too slow, options are decoding in parallel, or sending uncompressed points (about three times faster to decode, about twice the size), which must be decided before the spec is fixed.
- **Quantum.** Neither curve resists a quantum attacker, and neither does today's scheme. This migration raises classical security and shrinks ballots; it is not a post-quantum step.
- **No rollback of data.** Once a curve election exists, the code that reads it must stay. The default can be flipped back for new elections at any time.
- **`@noble/curves`.** Unverified here: that it rejects an x coordinate at or above the field prime, its audit coverage of these two curves, and its classic-script build. Helios's own codec covers the first.
- **Ballot copying, accepted.** No proof can be bound to the voter, because the booth encrypts before the voter is identified. A voter can therefore copy another voter's published answer to a question, proofs included, into the same question of their own ballot, and it will verify and be counted. Binding the question and answer index stops a copied proof being moved to a different position, not this. By decision, the tally does not check for duplicate ciphertexts.
- **First real use of a second datatype family.** The layer was designed for it but it has never been exercised end to end; Phase A exists to find the surprises before any crypto depends on it.
