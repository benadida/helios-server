import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

import {
  CURVES,
  CurveName,
  ECCiphertext,
  ECDLogProof,
  ECPoint,
  ECPublicKey,
  ECSecretKey,
  ECZKDisjunctiveProof,
  ECZKProof,
  Election,
  EncryptedVote,
  Tally,
  Trustee,
  buildChoiceProofTranscript,
  buildDecryptionProofTranscript,
  buildKeyProofTranscript,
  buildOverallProofTranscript,
  compactSortedJSON,
  decodeScalar,
  encodeScalar,
  hashB64,
  pythonToJSON,
} from '../src/index';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..', '..');
const pyScript = path.join(__dirname, 'gen_python_vectors.py');

function runPython(args: string[], stdin?: string): string {
  return execFileSync('uv', ['run', 'python', pyScript, ...args], {
    cwd: repoRoot,
    input: stdin,
    encoding: 'utf8',
    maxBuffer: 20 * 1024 * 1024,
  });
}

const pyVectors = JSON.parse(runPython(['generate']));

for (const curve of ['P-384', 'P-521'] as CurveName[]) {
  test(`AC4.1 & AC4.2: Python vectors verify and match byte-for-byte in TypeScript (${curve})`, () => {
    const vec = pyVectors[curve];
    const G = ECPoint.generator(curve);
    const O = ECPoint.identity(curve);

    // Points & scalars match byte-for-byte
    assert.equal(O.encode(), vec.points.identity);
    assert.equal(O.encode(), 'AA');
    assert.equal(G.encode(), vec.points.generator);
    assert.equal(G.add(G).encode(), vec.points['2G']);
    const k = decodeScalar(curve, vec.points.k);
    assert.equal(encodeScalar(curve, k), vec.points.k);
    assert.equal(G.mul(k).encode(), vec.points.kG);

    // Election hash
    const election = Election.fromJSONString(vec.election_raw_json);
    assert.equal(election.get_hash(), vec.election_hash);
    assert.equal(election.curve, curve);

    // Trustees & key proofs
    const trustees: Trustee[] = vec.trustees.map((t: Record<string, unknown>) =>
      Trustee.fromJSONObject(t, curve)
    );
    let combinedKey: ECPublicKey | null = null;
    for (const tr of trustees) {
      assert.equal(tr.public_key.getHash(), tr.public_key_hash);
      assert.equal(
        tr.public_key.verifyKnowledgeOfSecretKey(tr.pok, election.uuid, tr.uuid),
        true
      );
      // AC2.3: replay against wrong election or wrong trustee fails
      assert.equal(
        tr.public_key.verifyKnowledgeOfSecretKey(tr.pok, 'wrong-election', tr.uuid),
        false
      );
      assert.equal(
        tr.public_key.verifyKnowledgeOfSecretKey(tr.pok, election.uuid, 'wrong-trustee'),
        false
      );
      combinedKey = combinedKey ? combinedKey.multiply(tr.public_key) : tr.public_key;
    }
    assert.ok(combinedKey && combinedKey.equals(election.public_key));

    // Verify Python ballot1 & ballot2 + tracker + encryption audit
    const vote1 = EncryptedVote.fromJSONObject(vec.vote1, election)!;
    assert.equal(vote1.get_hash(), vec.vote1_tracker);
    assert.equal(vote1.verifyProofs(election.public_key), true);

    const vote1Audit = EncryptedVote.fromJSONObject(vec.vote1_with_randomness, election)!;
    assert.equal(vote1Audit.verifyEncryption(election.questions, election.public_key), true);
    assert.equal(vote1Audit.verifyProofs(election.public_key), true);

    const vote2 = EncryptedVote.fromJSONObject(vec.vote2, election)!;
    assert.equal(vote2.verifyProofs(election.public_key), true);

    // AC4.3: P-384 choice + 0/1 proof encoded chars <= 388
    const c0 = vec.vote1.answers[0].choices[0];
    const p0 = vec.vote1.answers[0].individual_proofs[0];
    const encodedChars =
      c0.alpha.length +
      c0.beta.length +
      p0.reduce(
        (acc: number, sp: { commitment: string; challenge: string; response: string }) =>
          acc + sp.commitment.length + sp.challenge.length + sp.response.length,
        0
      );
    if (curve === 'P-384') {
      assert.equal(encodedChars, 388);
    } else {
      assert.equal(encodedChars, 532);
    }

    // Transcripts match byte-for-byte
    const p2 = G.add(G);
    const kG = G.mul(k);
    const tally = Tally.fromJSONObject(vec.tally, election.public_key);

    const tKey = buildKeyProofTranscript(curve, election.uuid, trustees[0].uuid, trustees[0].public_key.y, p2);
    assert.equal(Buffer.from(tKey.toBytes()).toString('hex'), vec.transcripts.key.bytes_hex);
    assert.equal(encodeScalar(curve, tKey.challenge(curve)), vec.transcripts.key.challenge);

    const tChoice = buildChoiceProofTranscript(
      curve, election.get_hash(), 0, 1, election.public_key.y,
      vote1.encrypted_answers[0].choices[1].alpha,
      vote1.encrypted_answers[0].choices[1].beta,
      [0, 1],
      [[G, p2], [kG, O]]
    );
    assert.equal(Buffer.from(tChoice.toBytes()).toString('hex'), vec.transcripts.choice.bytes_hex);
    assert.equal(encodeScalar(curve, tChoice.challenge(curve)), vec.transcripts.choice.challenge);

    const tOverall = buildOverallProofTranscript(
      curve, election.get_hash(), 0, election.public_key.y,
      tally.tally[0][0].alpha, tally.tally[0][0].beta,
      [0, 1],
      [[G, p2], [kG, O]]
    );
    assert.equal(Buffer.from(tOverall.toBytes()).toString('hex'), vec.transcripts.overall.bytes_hex);
    assert.equal(encodeScalar(curve, tOverall.challenge(curve)), vec.transcripts.overall.challenge);

    const tDec = buildDecryptionProofTranscript(
      curve, election.get_hash(), 0, 1, trustees[0].public_key.y,
      tally.tally[0][1].alpha, tally.tally[0][1].beta,
      trustees[0].decryption_factors![0][1], G, p2
    );
    assert.equal(Buffer.from(tDec.toBytes()).toString('hex'), vec.transcripts.decryption.bytes_hex);
    assert.equal(encodeScalar(curve, tDec.challenge(curve)), vec.transcripts.decryption.challenge);

    // Verify decryption factors & proofs, and decrypted tally counts
    for (let q = 0; q < tally.tally.length; q++) {
      for (let a = 0; a < tally.tally[q].length; a++) {
        const cell = tally.tally[q][a];
        const dfs: ECPoint[] = [];
        for (const tr of trustees) {
          const df = tr.decryption_factors![q][a];
          const dp = tr.decryption_proofs![q][a];
          assert.equal(
            tr.public_key.verifyDecryptionFactor(cell, df, dp, election.get_hash(), q, a),
            true
          );
          dfs.push(df);
        }
        const decrypted = cell.decrypt(dfs);
        const expectedPoint = G.mul(BigInt(vec.expected_result[q][a]));
        assert.equal(decrypted.equals(expectedPoint), true);
      }
    }

    // Verify empty tally decrypts to 0 (identity) and proofs verify
    const emptyTally = Tally.fromJSONObject(vec.empty_tally, election.public_key);
    for (let q = 0; q < emptyTally.tally.length; q++) {
      for (let a = 0; a < emptyTally.tally[q].length; a++) {
        const cell = emptyTally.tally[q][a];
        assert.equal(cell.alpha.isIdentity, true);
        assert.equal(cell.beta.isIdentity, true);
        const dfs: ECPoint[] = [];
        for (let tIdx = 0; tIdx < vec.trustees.length; tIdx++) {
          const rawT = vec.trustees[tIdx];
          const df = ECPoint.decode(curve, rawT.empty_decryption_factors[q][a]);
          const dp = ECZKProof.fromJSONObject(rawT.empty_decryption_proofs[q][a], curve);
          assert.equal(
            trustees[tIdx].public_key.verifyDecryptionFactor(cell, df, dp, election.get_hash(), q, a),
            true
          );
          dfs.push(df);
        }
        assert.equal(cell.decrypt(dfs).isIdentity, true);
      }
    }
  });

  test(`AC3 & AC2.6: Strict decoding and proof commitment rejections in TypeScript (${curve})`, () => {
    const bad = pyVectors[curve].bad_inputs;
    const otherCurve: CurveName = curve === 'P-384' ? 'P-521' : 'P-384';

    assert.throws(() => ECPoint.decode(curve, bad.off_curve));
    assert.throws(() => ECPoint.decode(curve, bad.x_eq_p));
    assert.throws(() => ECPoint.decode(curve, bad.bad_trailing_b64));
    assert.throws(() => ECPoint.decode(curve, bad.padded_b64));
    assert.throws(() => ECPoint.decode(curve, bad.std_b64));
    assert.throws(() => ECPoint.decode(curve, bad.wrong_prefix));
    assert.throws(() => ECPoint.decode(curve, bad.bad_identity_trailing));
    assert.throws(() => ECPoint.decode(curve, ECPoint.generator(otherCurve).encode()));

    assert.throws(() => decodeScalar(curve, bad.scalar_eq_n));
    assert.throws(() => decodeScalar(curve, bad.padded_b64));

    // Identity rejected as public key
    assert.throws(() => ECPublicKey.fromJSONObject({ curve, y: 'AA' }, curve));

    // Commitment strictness
    const zeroScalar = encodeScalar(curve, 0n);
    assert.throws(() => ECZKProof.fromJSONObject({ challenge: zeroScalar, response: zeroScalar }, curve));
    assert.throws(() => ECZKProof.fromJSONObject({ commitment: 'x', challenge: zeroScalar, response: zeroScalar }, curve));
    assert.throws(() => ECZKProof.fromJSONObject({ commitment: null, challenge: zeroScalar, response: zeroScalar }, curve));
    assert.throws(() => ECDLogProof.fromJSONObject({ challenge: zeroScalar, response: zeroScalar }, curve));
    assert.throws(() => ECDLogProof.fromJSONObject({ commitment: 'AA', challenge: zeroScalar, response: zeroScalar }, curve));
  });
}

test('AC4.1: TypeScript-generated keys, ballots, proofs, and decryptions verify in Python', () => {
  const payload: Record<string, unknown> = {};
  for (const curve of ['P-384', 'P-521'] as CurveName[]) {
    const electionUuid = '99999999-2222-3333-4444-555555555555';
    const t1Uuid = 'cccc1111-2222-3333-4444-555555555555';
    const t2Uuid = 'dddd1111-2222-3333-4444-555555555555';

    const sk1 = ECSecretKey.generate(curve);
    const sk2 = ECSecretKey.generate(curve);
    const combinedPk = sk1.pk.multiply(sk2.pk);

    const pok1 = sk1.proveKnowledge(electionUuid, t1Uuid);
    const pok2 = sk2.proveKnowledge(electionUuid, t2Uuid);

    const questions = [
      {
        answer_urls: [null, null, null],
        answers: ['Alice', 'Bob', 'Carol'],
        choice_type: 'approval',
        max: 1,
        min: 0,
        question: 'President?',
        result_type: 'absolute',
        short_name: 'President?',
        tally_type: 'homomorphic',
      },
      {
        answer_urls: [null, null],
        answers: ['Yes', 'No'],
        choice_type: 'approval',
        max: null,
        min: 0,
        question: 'Approval?',
        result_type: 'absolute',
        short_name: 'Approval?',
        tally_type: 'homomorphic',
      },
    ];

    const electionDict = {
      cast_url: `http://localhost:8000/helios/elections/${electionUuid}/cast`,
      curve,
      description: 'TS-generated test election',
      frozen_at: '2026-12-30 00:00:00',
      name: 'TS EC Election',
      openreg: true,
      public_key: combinedPk.toJSONObject(),
      questions,
      short_name: `ts-ec-${curve.toLowerCase()}`,
      use_voter_aliases: false,
      uuid: electionUuid,
      voters_hash: null,
      voting_ends_at: null,
      voting_starts_at: null,
    };

    const electionRawJson = pythonToJSON(electionDict);
    const election = Election.fromJSONString(electionRawJson);

    const vote = new EncryptedVote(election, [[2], [0]]);
    assert.equal(vote.verifyProofs(election.public_key), true);
    assert.equal(vote.verifyEncryption(election.questions, election.public_key), true);

    // Tally is just this single vote
    const tallyCells: ECCiphertext[][] = vote.encrypted_answers.map((ea) => ea.choices);
    const dec1 = tallyCells.map((q, qIdx) =>
      q.map((c, aIdx) => sk1.decryptionFactorAndProof(c, election.get_hash(), qIdx, aIdx))
    );
    const dec2 = tallyCells.map((q, qIdx) =>
      q.map((c, aIdx) => sk2.decryptionFactorAndProof(c, election.get_hash(), qIdx, aIdx))
    );

    payload[curve] = {
      election_uuid: electionUuid,
      election_raw_json: electionRawJson,
      election_hash: election.get_hash(),
      trustees: [
        {
          uuid: t1Uuid,
          public_key: sk1.pk.toJSONObject(),
          public_key_hash: sk1.pk.getHash(),
          pok: pok1.toJSONObject(),
          decryption_factors: dec1.map((q) => q.map((r) => r.decryption_factor.encode())),
          decryption_proofs: dec1.map((q) => q.map((r) => r.decryption_proof.toJSONObject())),
        },
        {
          uuid: t2Uuid,
          public_key: sk2.pk.toJSONObject(),
          public_key_hash: sk2.pk.getHash(),
          pok: pok2.toJSONObject(),
          decryption_factors: dec2.map((q) => q.map((r) => r.decryption_factor.encode())),
          decryption_proofs: dec2.map((q) => q.map((r) => r.decryption_proof.toJSONObject())),
        },
      ],
      vote: vote.toJSONObject(false),
      vote_tracker: vote.get_hash(),
      expected_result: [[0, 0, 1], [1, 0]],
    };
  }

  const res = runPython(['verify'], JSON.stringify(payload));
  assert.equal(res.trim(), 'OK');
});

test('Classic-script bundle loads in Worker sandbox and serializes cleanly via jQuery.toJSON', () => {
  const bundleCode = fs.readFileSync(path.join(repoRoot, 'heliosbooth', 'js', 'ec-crypto.js'), 'utf8');
  const jqueryJsonCode = fs.readFileSync(path.join(repoRoot, 'helios', 'media', 'helios', 'jquery.json.min.js'), 'utf8');

  const jQuery: Record<string, unknown> = {};
  const sandbox: Record<string, unknown> = {
    crypto: crypto.webcrypto,
    TextEncoder,
    TextDecoder,
    Uint8Array,
    Int8Array,
    DataView,
    ArrayBuffer,
    BigInt,
    console,
    jQuery,
    $: jQuery,
  };
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;

  vm.runInNewContext(bundleCode, sandbox);
  vm.runInNewContext(jqueryJsonCode, sandbox);

  const EC = sandbox.HELIOS_EC as typeof import('../src/index');
  const toJSON = jQuery.toJSON as (o: unknown) => string;

  const sk = EC.ECSecretKey.generate('P-384');
  const pok = sk.proveKnowledge('elec-uuid', 'trustee-uuid');

  // jQuery.toJSON must match Python's json.dumps(d, sort_keys=True) byte for byte
  const pkJson = toJSON(sk.pk);
  assert.equal(pkJson, EC.pythonToJSON(sk.pk.toJSONObject()));
  assert.equal(EC.hashB64(pkJson), sk.pk.getHash());

  // Secret key and proof round-trip through jQuery.toJSON with no '{}' BigInt corruption
  const skJson = toJSON(sk);
  assert.ok(!skJson.includes('{}'));
  const skParsed = EC.ECSecretKey.fromJSONObject(JSON.parse(skJson), 'P-384');
  assert.equal(skParsed.x, sk.x);
  assert.equal(skParsed.pk.equals(sk.pk), true);

  const pkAndPokJson = toJSON({ pok, public_key: sk.pk });
  assert.ok(!pkAndPokJson.includes('{}'));
  const parsed = JSON.parse(pkAndPokJson);
  const pokRT = EC.ECDLogProof.fromJSONObject(parsed.pok, 'P-384');
  assert.equal(sk.pk.verifyKnowledgeOfSecretKey(pokRT, 'elec-uuid', 'trustee-uuid'), true);

  // B2: ECPoint.mul accepts JS number safely even if global BigInt is shadowed
  assert.equal(EC.ECPoint.generator('P-384').mul(3).equals(EC.ECPoint.generator('P-384').mul(3n)), true);
});

test('H1 & B1/B2: Real script load order with legacy jscrypto/bigint.js works for EC and legacy workers', () => {
  const boothDir = path.join(repoRoot, 'heliosbooth');
  const verifierDir = path.join(repoRoot, 'heliosverifier');
  const mediaDir = path.join(repoRoot, 'helios', 'media', 'helios');

  function makeBrowserSandbox(baseDir: string) {
    const messages: unknown[] = [];
    const loc = { href: 'http://localhost:8000/booth/vote.html', host: 'localhost:8000', pathname: '/booth/vote.html', search: '', hash: '' };
    const sandbox: Record<string, unknown> = {
      crypto: crypto.webcrypto,
      TextEncoder,
      TextDecoder,
      Uint8Array,
      Int8Array,
      DataView,
      ArrayBuffer,
      BigInt,
      console,
      setTimeout,
      clearTimeout,
      setInterval,
      clearInterval,
      location: loc,
      navigator: { appName: 'Netscape', userAgent: 'Mozilla/5.0' },
      document: {
        location: loc,
        documentElement: { style: {} },
        createElement: () => ({ style: {}, getElementsByTagName: () => [], appendChild: () => {} }),
        getElementsByTagName: () => [],
        addEventListener: () => {},
      },
      postMessage: (msg: unknown) => messages.push(msg),
      importScripts: (...scripts: string[]) => {
        for (const rel of scripts) {
          const code = fs.readFileSync(path.join(baseDir, rel), 'utf8');
          vm.runInContext(code, ctx, { filename: rel });
        }
      },
      _messages: messages,
    };
    sandbox.self = sandbox;
    sandbox.window = sandbox;
    sandbox.globalThis = sandbox;
    const ctx = vm.createContext(sandbox);
    return { sandbox, ctx, messages };
  }

  // 1. Test real boothworker-single.js (imports legacy jscrypto/bigint.js BEFORE ec-crypto.js)
  {
    const { sandbox, ctx, messages } = makeBrowserSandbox(boothDir);
    const workerCode = fs.readFileSync(path.join(boothDir, 'boothworker-single.js'), 'utf8');
    vm.runInContext(workerCode, ctx, { filename: 'boothworker-single.js' });

    // Confirm legacy BigInt really shadowed global BigInt
    assert.notEqual(sandbox.BigInt, BigInt);
    assert.ok(sandbox.HELIOS_EC, 'HELIOS_EC must initialize despite shadowed BigInt');
    assert.equal(typeof sandbox.onmessage, 'function');

    const onmessage = sandbox.onmessage as (ev: { data: unknown }) => void;

    // 1a. EC P-384 encryption inside real boothworker-single.js
    const vec384 = pyVectors['P-384'];
    onmessage({ data: { type: 'setup', election: vec384.election_raw_json } });
    onmessage({ data: { type: 'encrypt', q_num: 0, answer: [1], id: 42 } });
    const ecResultMsg = messages.find((m) => (m as { type?: string }).type === 'result') as {
      q_num: number;
      encrypted_answer: Record<string, unknown>;
      id: number;
    };
    assert.ok(ecResultMsg, 'boothworker-single.js must return EC encryption result');
    assert.equal(ecResultMsg.id, 42);
    const el384 = Election.fromJSONString(vec384.election_raw_json);
    const voteObj = {
      answers: [
        ecResultMsg.encrypted_answer,
        // encrypt q1 too
      ],
      election_hash: el384.get_hash(),
      election_uuid: el384.uuid,
    };
    onmessage({ data: { type: 'encrypt', q_num: 1, answer: [0], id: 43 } });
    const ecResultMsg2 = messages.filter((m) => (m as { type?: string }).type === 'result')[1] as {
      encrypted_answer: Record<string, unknown>;
    };
    voteObj.answers.push(ecResultMsg2.encrypted_answer);
    const ev = EncryptedVote.fromJSONObject(voteObj, el384)!;
    assert.equal(ev.verifyProofs(el384.public_key), true);

    // 1b. Legacy integer-group election still encrypts cleanly in boothworker-single.js
    const legacyFixture = JSON.parse(
      fs.readFileSync(path.join(repoRoot, 'helios', 'fixtures', 'legacy-election-expected.json'), 'utf8')
    );
    const prevCount = messages.filter((m) => (m as { type?: string }).type === 'result').length;
    onmessage({ data: { type: 'setup', election: JSON.stringify(legacyFixture) } });
    onmessage({ data: { type: 'encrypt', q_num: 0, answer: [0], id: 99 } });
    const afterResults = messages.filter((m) => (m as { type?: string }).type === 'result');
    assert.equal(afterResults.length, prevCount + 1, 'Legacy worker encryption must still succeed');
  }

  // 2. Test real verifierworker.js (imports legacy jscrypto + ec-crypto.js + verifier.js)
  {
    const { sandbox, ctx, messages } = makeBrowserSandbox(boothDir);
    const workerCode = fs.readFileSync(path.join(boothDir, 'verifierworker.js'), 'utf8');
    vm.runInContext(workerCode, ctx, { filename: 'verifierworker.js' });
    assert.notEqual(sandbox.BigInt, BigInt);
    const onmessage = sandbox.onmessage as (ev: { data: unknown }) => void;

    const vec384 = pyVectors['P-384'];
    onmessage({ data: { type: 'verify', election: vec384.election_raw_json, vote: vec384.vote1_with_randomness } });
    const resMsg = messages.find((m) => (m as { type?: string }).type === 'result') as { result: boolean };
    assert.ok(resMsg);
    assert.equal(resMsg.result, true);
  }

  // 3. Test real load order of vote.html (compressed bundle -> ec-crypto.js), verify.html, and cryptobase.html
  for (const [label, dir, scripts] of [
    ['vote.html', boothDir, ['js/20160507-helios-booth-compressed.js', 'js/ec-crypto.js']],
    [
      'verify.html',
      verifierDir,
      [
        'js/jscrypto/jsbn.js', 'js/jscrypto/jsbn2.js', 'js/jscrypto/sjcl.js', 'js/underscore-min.js',
        'js/jscrypto/class.js', 'js/jscrypto/bigint.js', 'js/jscrypto/random.js',
        'js/jscrypto/elgamal.js', 'js/jscrypto/sha1.js', 'js/jscrypto/sha2.js',
        'js/jscrypto/helios.js', 'js/ec-crypto.js',
      ],
    ],
    [
      'cryptobase.html',
      mediaDir,
      [
        'underscore-min.js', 'jscrypto/jsbn.js', 'jscrypto/jsbn2.js', 'jscrypto/sjcl.js',
        'jscrypto/class.js', 'jscrypto/bigint.js', 'jscrypto/random.js',
        'jscrypto/elgamal.js', 'jscrypto/sha1.js', 'jscrypto/sha2.js',
        'jscrypto/helios.js', 'ec-crypto.js',
      ],
    ],
  ] as const) {
    const { sandbox, ctx } = makeBrowserSandbox(dir);
    for (const rel of scripts) {
      const code = fs.readFileSync(path.join(dir, rel), 'utf8');
      vm.runInContext(code, ctx, { filename: `${label}:${rel}` });
    }
    const EC = sandbox.HELIOS_EC as typeof import('../src/index');
    assert.ok(EC, `${label} must expose HELIOS_EC`);
    const sk = EC.ECSecretKey.generate('P-384');
    assert.equal(sk.checkKeyMatch(), true);
    // B2 check under shadowed BigInt: mul with JS number
    const p3 = EC.ECPoint.generator('P-384').mul(3);
    assert.equal(p3.equals(EC.ECPoint.generator('P-384').add(EC.ECPoint.generator('P-384')).add(EC.ECPoint.generator('P-384'))), true);
  }
});

test('L1 & L2: pythonToJSON escapes non-ASCII and strict ballot decoding rejects missing/non-string fields', () => {
  assert.equal(pythonToJSON({ name: 'café' }), '{"name": "caf\\u00e9"}');

  const vec384 = pyVectors['P-384'];
  const el = Election.fromJSONString(vec384.election_raw_json);
  // Missing overall_proof rejected
  const badAns = JSON.parse(JSON.stringify(vec384.vote1));
  delete badAns.answers[0].overall_proof;
  assert.throws(() => EncryptedVote.fromJSONObject(badAns, el));

  // Non-string election_hash / election_uuid rejected
  const badHash = JSON.parse(JSON.stringify(vec384.vote1));
  badHash.election_hash = null;
  assert.throws(() => EncryptedVote.fromJSONObject(badHash, el));

  const badUuid = JSON.parse(JSON.stringify(vec384.vote1));
  badUuid.election_uuid = 123;
  assert.throws(() => EncryptedVote.fromJSONObject(badUuid, el));

  // Election.get_hash() throws if not constructed from raw JSON
  const rawObj = JSON.parse(vec384.election_raw_json);
  const elNoRaw = Election.fromJSONObject(rawObj);
  assert.throws(() => elNoRaw.get_hash());

  // Fable H1: audit trail answer must be distinct integer indices in [0, choices.length)
  // Prevents a cheating booth showing "Bob" via answer: ["1"] on a blank ballot.
  for (const badAnswer of [['1'], [1, 1], [-1], [99], [0.5], '1']) {
    const tampered = JSON.parse(JSON.stringify(vec384.vote1_with_randomness));
    tampered.answers[0].answer = badAnswer;
    assert.throws(() => EncryptedVote.fromJSONObject(tampered, el));
  }

  // Fable L5: __proto__ key in JSON cannot clobber Election prototype
  const protoJson = '{"__proto__": {"polluted": true}, ' + vec384.election_raw_json.slice(1);
  const protoEl = Election.fromJSONString(protoJson);
  assert.equal(typeof protoEl.get_hash, 'function');
  assert.equal((protoEl as unknown as Record<string, unknown>).polluted, undefined);
});

test('Worker isolation: legacy boothworker-single.js and verifierworker.js survive ec-crypto.js failure', () => {
  const boothDir = path.join(repoRoot, 'heliosbooth');
  const legacyElectionRaw = fs.readFileSync(
    path.join(repoRoot, 'helios', 'fixtures', 'legacy-election-expected.json'),
    'utf8'
  );
  const vec384 = pyVectors['P-384'];

  function makeFailingEcSandbox() {
    const messages: unknown[] = [];
    const sandbox: Record<string, unknown> = {
      crypto: crypto.webcrypto,
      TextEncoder,
      TextDecoder,
      Uint8Array,
      Int8Array,
      DataView,
      ArrayBuffer,
      BigInt,
      console,
      navigator: { appName: 'Netscape', userAgent: 'Mozilla/5.0' },
      document: { location: { pathname: '/' } },
      postMessage: (msg: unknown) => messages.push(msg),
      importScripts: (...scripts: string[]) => {
        for (const rel of scripts) {
          if (rel === 'js/ec-crypto.js') {
            throw new SyntaxError('Simulated pre-BigInt / 404 ec-crypto.js failure');
          }
          const code = fs.readFileSync(path.join(boothDir, rel), 'utf8');
          vm.runInContext(code, ctx, { filename: rel });
        }
      },
    };
    sandbox.self = sandbox;
    sandbox.window = sandbox;
    sandbox.globalThis = sandbox;
    const ctx = vm.createContext(sandbox);
    return { sandbox, ctx, messages };
  }

  // 1. boothworker-single.js: legacy election still encrypts; EC election throws explicitly
  {
    const { sandbox, ctx, messages } = makeFailingEcSandbox();
    const workerCode = fs.readFileSync(path.join(boothDir, 'boothworker-single.js'), 'utf8');
    vm.runInContext(workerCode, ctx, { filename: 'boothworker-single.js' });
    assert.equal(typeof sandbox.HELIOS_EC, 'undefined');
    assert.equal(typeof sandbox.onmessage, 'function');

    const onmessage = sandbox.onmessage as (ev: { data: unknown }) => void;
    onmessage({ data: { type: 'setup', election: legacyElectionRaw } });
    onmessage({ data: { type: 'encrypt', q_num: 0, answer: [0], id: 7 } });
    const res = messages.find((m) => (m as { type?: string }).type === 'result') as { id: number };
    assert.ok(res && res.id === 7, 'Legacy booth worker must still encrypt when ec-crypto.js fails');

    assert.throws(() => onmessage({ data: { type: 'setup', election: vec384.election_raw_json } }));
  }

  // 2. verifierworker.js: survives ec-crypto.js failure; returns false (not silent legacy pass) on EC election
  {
    const { sandbox, ctx, messages } = makeFailingEcSandbox();
    const workerCode = fs.readFileSync(path.join(boothDir, 'verifierworker.js'), 'utf8');
    vm.runInContext(workerCode, ctx, { filename: 'verifierworker.js' });
    assert.equal(typeof sandbox.HELIOS_EC, 'undefined');
    assert.equal(typeof sandbox.onmessage, 'function');

    const onmessage = sandbox.onmessage as (ev: { data: unknown }) => void;
    onmessage({ data: { type: 'verify', election: vec384.election_raw_json, vote: vec384.vote1_with_randomness } });
    const res = messages.find((m) => (m as { type?: string }).type === 'result') as { result: boolean };
    assert.ok(res);
    assert.equal(res.result, false);
  }
});

test('TypeScript EncryptedVote.verifyProofs rejects forged, swapped, overvote, identity-alpha, and relabelled ballots', () => {
  for (const curve of ['P-384', 'P-521'] as CurveName[]) {
    const vec = pyVectors[curve];
    const election = Election.fromJSONString(vec.election_raw_json);
    const pk = election.public_key;

    // 1. Encryption of 2 with attempted forged proof over [0, 1]
    {
      const vote = EncryptedVote.fromJSONObject(JSON.parse(JSON.stringify(vec.vote1)), election)!;
      const { ciphertext: c2, r: r2 } = pk.encryptReturnR(2);
      const forged = c2.generateDisjunctiveProof([0, 1], 1, r2, election.get_hash(), 0, 0);
      vote.encrypted_answers[0].choices[0] = c2;
      vote.encrypted_answers[0].individual_proofs[0] = forged;
      assert.equal(vote.verifyProofs(pk), false);
    }

    // 2. Overvote (valid 0/1 proof for answer 0 when answer 1 is already 1, so sum=2 > max=1)
    {
      const vote = EncryptedVote.fromJSONObject(JSON.parse(JSON.stringify(vec.vote1)), election)!;
      const { ciphertext: c1, r: r1 } = pk.encryptReturnR(1);
      const p1 = c1.generateDisjunctiveProof([0, 1], 1, r1, election.get_hash(), 0, 0);
      vote.encrypted_answers[0].choices[0] = c1;
      vote.encrypted_answers[0].individual_proofs[0] = p1;
      assert.equal(vote.verifyProofs(pk), false);
    }

    // 3. Identity alpha on ballot choice rejected
    {
      const vote = EncryptedVote.fromJSONObject(JSON.parse(JSON.stringify(vec.vote1)), election)!;
      const idAlpha = new ECCiphertext(curve, ECPoint.identity(curve), ECPoint.generator(curve), pk);
      vote.encrypted_answers[0].choices[0] = idAlpha;
      assert.equal(vote.verifyProofs(pk), false);
    }

    // 4. Proof moved between answer indices rejected
    {
      const vote = EncryptedVote.fromJSONObject(JSON.parse(JSON.stringify(vec.vote1)), election)!;
      const tmpC = vote.encrypted_answers[0].choices[0];
      const tmpP = vote.encrypted_answers[0].individual_proofs[0];
      vote.encrypted_answers[0].choices[0] = vote.encrypted_answers[0].choices[1];
      vote.encrypted_answers[0].individual_proofs[0] = vote.encrypted_answers[0].individual_proofs[1];
      vote.encrypted_answers[0].choices[1] = tmpC;
      vote.encrypted_answers[0].individual_proofs[1] = tmpP;
      assert.equal(vote.verifyProofs(pk), false);
    }

    // 5. Missing choice / missing proof / missing answer / extra overall_proof rejected
    {
      const v1 = EncryptedVote.fromJSONObject(JSON.parse(JSON.stringify(vec.vote1)), election)!;
      v1.encrypted_answers[0].choices.pop();
      assert.equal(v1.verifyProofs(pk), false);

      const v2 = EncryptedVote.fromJSONObject(JSON.parse(JSON.stringify(vec.vote1)), election)!;
      v2.encrypted_answers.pop();
      assert.equal(v2.verifyProofs(pk), false);

      const v3 = EncryptedVote.fromJSONObject(JSON.parse(JSON.stringify(vec.vote1)), election)!;
      v3.encrypted_answers[1].overall_proof = v3.encrypted_answers[0].overall_proof;
      assert.equal(v3.verifyProofs(pk), false);
    }

    // 6. Relabelled election_hash or election_uuid rejected
    {
      const vHash = EncryptedVote.fromJSONObject(JSON.parse(JSON.stringify(vec.vote1)), election)!;
      vHash.election_hash = 'wrong-election-hash';
      assert.equal(vHash.verifyProofs(pk), false);

      const vUuid = EncryptedVote.fromJSONObject(JSON.parse(JSON.stringify(vec.vote1)), election)!;
      vUuid.election_uuid = 'wrong-election-uuid';
      assert.equal(vUuid.verifyProofs(pk), false);
    }

    // 7. Non-string curve, audit randomness, and decryption factor entries rejected (no String() coercion of arrays)
    {
      const badElection = JSON.parse(vec.election_raw_json);
      badElection.curve = [curve];
      assert.throws(() => Election.fromJSONObject(badElection));

      const auditVote = JSON.parse(JSON.stringify(vec.vote1_with_randomness));
      auditVote.answers[0].randomness[0] = [auditVote.answers[0].randomness[0]];
      assert.throws(() => EncryptedVote.fromJSONObject(auditVote, election));

      const badTrustee = JSON.parse(JSON.stringify(vec.trustees[0]));
      badTrustee.decryption_factors[0][0] = [badTrustee.decryption_factors[0][0]];
      assert.throws(() => Trustee.fromJSONObject(badTrustee, curve));
    }
  }
});
