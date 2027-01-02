/**
 * HELIOS.*-compatible browser interface for Elliptic-Curve ElGamal elections.
 *
 * Presents the exact methods used by heliosbooth, heliosverifier, and the
 * trustee pages without touching any legacy jscrypto files.
 */

import {
  CURVES,
  CurveName,
  ECCiphertext,
  ECDLogProof,
  ECPoint,
  ECPublicKey,
  ECScalar,
  ECSecretKey,
  ECZKDisjunctiveProof,
  ECZKProof,
  compactSortedJSON,
  getCurve,
  hashB64,
  pythonToJSON,
  randomNonZeroScalar,
} from './ec';

export interface HeliosQuestion {
  answers: string[];
  answer_urls?: Array<string | null>;
  choice_type?: string;
  max: number | null;
  min?: number | null;
  question?: string;
  result_type?: string;
  short_name?: string;
  tally_type?: string;
  randomize_answer_order?: boolean;
}

export interface ProgressTracker {
  addTicks(n: number): void;
  tick(): void;
}

export function isECElectionJSON(rawOrObj: unknown): boolean {
  let obj: unknown = rawOrObj;
  if (typeof rawOrObj === 'string') {
    try {
      obj = JSON.parse(rawOrObj);
    } catch {
      return false;
    }
  }
  if (!obj || typeof obj !== 'object') return false;
  const curve = (obj as Record<string, unknown>).curve;
  return curve === 'P-384' || curve === 'P-521';
}

export function getBogusPublicKey(curve: CurveName): ECPublicKey {
  return new ECPublicKey(curve, ECPoint.generator(curve));
}

function rangeInts(min: number, max: number): number[] {
  const out: number[] = [];
  for (let i = min; i <= max; i++) out.push(i);
  return out;
}

export class Election {
  readonly isEC = true;
  curve!: CurveName;
  uuid!: string;
  name!: string;
  short_name!: string;
  description!: string;
  questions: HeliosQuestion[] = [];
  public_key!: ECPublicKey;
  cast_url!: string;
  frozen_at: string | null = null;
  openreg = false;
  voters_hash: string | null = null;
  use_voter_aliases = false;
  voting_starts_at: string | null = null;
  voting_ends_at: string | null = null;
  election_hash?: string;
  hash?: string;
  BOGUS_P?: boolean;
  question_answer_orderings?: number[][];

  get_hash(): string {
    if (this.election_hash) return this.election_hash;
    throw new Error('Election hash must be computed from raw server JSON via Election.fromJSONString');
  }

  toJSONObject(): Record<string, unknown> {
    return {
      cast_url: this.cast_url,
      curve: this.curve,
      description: this.description,
      frozen_at: this.frozen_at,
      name: this.name,
      openreg: this.openreg,
      public_key: this.public_key ? this.public_key.toJSONObject() : null,
      questions: this.questions,
      short_name: this.short_name,
      use_voter_aliases: this.use_voter_aliases,
      uuid: this.uuid,
      voters_hash: this.voters_hash,
      voting_ends_at: this.voting_ends_at,
      voting_starts_at: this.voting_starts_at,
    };
  }

  toJSON(): string {
    return JSON.stringify(this.toJSONObject());
  }

  static fromJSONString(rawJson: string): Election {
    const obj = JSON.parse(rawJson);
    const election = Election.fromJSONObject(obj);
    const h = hashB64(rawJson);
    election.election_hash = h;
    election.hash = h;
    return election;
  }

  static fromJSONObject(d: Record<string, unknown>): Election {
    if (typeof d.curve !== 'string') {
      throw new Error('Election curve must be a string');
    }
    const spec = getCurve(d.curve);
    const el = new Election();
    el.curve = spec.name;
    el.uuid = String(d.uuid);
    el.name = typeof d.name === 'string' ? d.name : '';
    el.short_name = typeof d.short_name === 'string' ? d.short_name : '';
    el.description = typeof d.description === 'string' ? d.description : '';
    el.questions = Array.isArray(d.questions) ? (d.questions as HeliosQuestion[]) : [];
    el.cast_url = typeof d.cast_url === 'string' ? d.cast_url : '';
    el.frozen_at = typeof d.frozen_at === 'string' ? d.frozen_at : null;
    el.openreg = Boolean(d.openreg);
    el.voters_hash = typeof d.voters_hash === 'string' ? d.voters_hash : null;
    el.use_voter_aliases = Boolean(d.use_voter_aliases);
    el.voting_starts_at = typeof d.voting_starts_at === 'string' ? d.voting_starts_at : null;
    el.voting_ends_at = typeof d.voting_ends_at === 'string' ? d.voting_ends_at : null;
    if (d.public_key) {
      el.public_key = ECPublicKey.fromJSONObject(d.public_key, spec.name);
    } else {
      el.public_key = getBogusPublicKey(spec.name);
      el.BOGUS_P = true;
    }
    return el;
  }
}

export class EncryptedAnswer {
  readonly isEC = true;
  curve!: CurveName;
  choices: ECCiphertext[] = [];
  individual_proofs: ECZKDisjunctiveProof[] = [];
  overall_proof: ECZKDisjunctiveProof | null = null;
  randomness: ECScalar[] | null = null;
  answer: number[] | null = null;

  constructor(
    question: HeliosQuestion | null = null,
    answer: number[] | null = null,
    pk: ECPublicKey | null = null,
    progress: ProgressTracker | null = null,
    electionHash: string | null = null,
    questionNum: number | null = null
  ) {
    if (question === null || answer === null || pk === null) {
      return;
    }
    if (electionHash === null || questionNum === null) {
      throw new Error('EC EncryptedAnswer requires electionHash and questionNum');
    }
    this.curve = pk.curve;
    this.answer = answer;
    const res = this.doEncryption(question, answer, pk, null, progress, electionHash, questionNum);
    this.choices = res.choices;
    this.randomness = res.randomness;
    this.individual_proofs = res.individual_proofs;
    this.overall_proof = res.overall_proof;
  }

  doEncryption(
    question: HeliosQuestion,
    answer: number[],
    pk: ECPublicKey,
    randomness: ECScalar[] | null,
    progress: ProgressTracker | null,
    electionHash: string | null,
    questionNum: number | null
  ): {
    choices: ECCiphertext[];
    randomness: ECScalar[];
    individual_proofs: ECZKDisjunctiveProof[];
    overall_proof: ECZKDisjunctiveProof | null;
  } {
    const curve = pk.curve;
    const spec = CURVES[curve];
    const choices: ECCiphertext[] = [];
    const individual_proofs: ECZKDisjunctiveProof[] = [];
    let overall_proof: ECZKDisjunctiveProof | null = null;

    const zeroOne = [0, 1];
    const generateNewRandomness = !randomness;
    const rands: ECScalar[] = randomness ? randomness : [];

    let numSelected = 0;
    const minAnswers = question.min ?? 0;
    const maxAnswers = question.max;

    let homSum = pk.identityCiphertext();
    let randSum = 0n;

    for (let i = 0; i < question.answers.length; i++) {
      const selected = answer.indexOf(i) !== -1;
      const plaintextIndex = selected ? 1 : 0;
      if (selected) numSelected += 1;

      if (generateNewRandomness) {
        rands[i] = new ECScalar(curve, randomNonZeroScalar(curve));
      }

      choices[i] = pk.encryptWithR(plaintextIndex, rands[i].value);

      if (generateNewRandomness) {
        if (electionHash === null || questionNum === null) {
          throw new Error('electionHash and questionNum are required for proof generation');
        }
        individual_proofs[i] = choices[i].generateDisjunctiveProof(
          zeroOne, plaintextIndex, rands[i].value, electionHash, questionNum, i
        );
      }

      if (maxAnswers !== null && maxAnswers !== undefined) {
        homSum = homSum.multiply(choices[i]);
        randSum = (randSum + rands[i].value) % spec.n;
      }

      if (progress) progress.tick();
    }

    if (generateNewRandomness && maxAnswers !== null && maxAnswers !== undefined) {
      if (numSelected < minAnswers) {
        throw new Error(`Need to select at least ${minAnswers} answer(s)`);
      }
      if (electionHash === null || questionNum === null) {
        throw new Error('electionHash and questionNum are required for overall proof generation');
      }
      const sumPlaintexts = rangeInts(minAnswers, maxAnswers);
      overall_proof = homSum.generateDisjunctiveProof(
        sumPlaintexts, numSelected - minAnswers, randSum, electionHash, questionNum, null
      );
      if (progress) {
        for (let i = 0; i < maxAnswers; i++) progress.tick();
      }
    }

    return { choices, randomness: rands, individual_proofs, overall_proof };
  }

  clearPlaintexts(): void {
    this.answer = null;
    this.randomness = null;
  }

  verifyEncryption(question: HeliosQuestion, pk: ECPublicKey): boolean {
    if (!this.answer || !this.randomness) return false;
    if (this.randomness.length !== question.answers.length) return false;
    const res = this.doEncryption(question, this.answer, pk, this.randomness, null, null, null);
    if (res.choices.length !== this.choices.length) return false;
    for (let i = 0; i < res.choices.length; i++) {
      if (!res.choices[i].equals(this.choices[i])) return false;
    }
    return true;
  }

  toJSONObject(includePlaintext = false): Record<string, unknown> {
    const obj: Record<string, unknown> = {
      choices: this.choices.map((c) => c.toJSONObject()),
      individual_proofs: this.individual_proofs.map((p) => p.toJSONObject()),
      overall_proof: this.overall_proof ? this.overall_proof.toJSONObject() : null,
    };
    if (includePlaintext && this.randomness && this.answer) {
      obj.answer = this.answer;
      obj.randomness = this.randomness.map((r) => r.toJSONObject());
    }
    return obj;
  }

  static fromJSONObject(d: Record<string, unknown>, election: Election): EncryptedAnswer {
    const ea = new EncryptedAnswer();
    const curve = election.curve;
    ea.curve = curve;
    if (!Array.isArray(d.choices) || !Array.isArray(d.individual_proofs)) {
      throw new Error('EncryptedAnswer choices and individual_proofs must be arrays');
    }
    ea.choices = d.choices.map((c) => ECCiphertext.fromJSONObject(c, curve, election.public_key));
    ea.individual_proofs = d.individual_proofs.map((p) => {
      const dp = ECZKDisjunctiveProof.fromJSONObject(p, curve);
      if (!dp) throw new Error('Individual proof cannot be null');
      return dp;
    });
    if (!('overall_proof' in d)) {
      throw new Error('EncryptedAnswer missing overall_proof');
    }
    ea.overall_proof =
      d.overall_proof !== null
        ? ECZKDisjunctiveProof.fromJSONObject(d.overall_proof, curve)
        : null;
    if ('randomness' in d || 'answer' in d) {
      if (!Array.isArray(d.randomness) || !Array.isArray(d.answer)) {
        throw new Error('EncryptedAnswer audit trail requires randomness and answer arrays');
      }
      if (d.randomness.length !== ea.choices.length) {
        throw new Error('EncryptedAnswer randomness length must match choices length');
      }
      const seen = new Set<number>();
      const validatedAnswer: number[] = [];
      for (const idx of d.answer) {
        if (typeof idx !== 'number' || !Number.isInteger(idx) || idx < 0 || idx >= ea.choices.length) {
          throw new Error('EncryptedAnswer audit trail answer must contain valid integer indices');
        }
        if (seen.has(idx)) {
          throw new Error('EncryptedAnswer audit trail answer cannot contain duplicate indices');
        }
        seen.add(idx);
        validatedAnswer.push(idx);
      }
      ea.randomness = d.randomness.map((r) => {
        if (typeof r !== 'string') {
          throw new Error('EncryptedAnswer randomness entries must be strings');
        }
        return ECScalar.decode(curve, r);
      });
      ea.answer = validatedAnswer;
    }
    return ea;
  }
}

export class EncryptedVote {
  readonly isEC = true;
  election_uuid!: string;
  election_hash!: string;
  election!: Election;
  encrypted_answers: EncryptedAnswer[] = [];

  constructor(election: Election | null = null, answers: number[][] | null = null, progress: ProgressTracker | null = null) {
    if (election === null) return;
    this.election = election;
    this.election_uuid = election.uuid;
    this.election_hash = election.get_hash();
    if (answers === null) return;

    const nQuestions = election.questions.length;
    if (progress) {
      for (const q of election.questions) {
        progress.addTicks(q.answers.length);
        if (q.max !== null && q.max !== undefined) progress.addTicks(q.max);
      }
    }
    for (let i = 0; i < nQuestions; i++) {
      this.encrypted_answers[i] = new EncryptedAnswer(
        election.questions[i], answers[i], election.public_key, progress, this.election_hash, i
      );
    }
  }

  clearPlaintexts(): void {
    for (const ea of this.encrypted_answers) {
      ea.clearPlaintexts();
    }
  }

  verifyEncryption(questions: HeliosQuestion[], pk: ECPublicKey): boolean {
    if (this.encrypted_answers.length !== questions.length) return false;
    for (let i = 0; i < questions.length; i++) {
      if (!this.encrypted_answers[i].verifyEncryption(questions[i], pk)) return false;
    }
    return true;
  }

  toJSONObject(includePlaintext = false): Record<string, unknown> {
    return {
      answers: this.encrypted_answers.map((ea) => ea.toJSONObject(includePlaintext)),
      election_hash: this.election_hash,
      election_uuid: this.election_uuid,
    };
  }

  get_hash(): string {
    return hashB64(compactSortedJSON(this.toJSONObject(false)));
  }

  get_audit_trail(): Record<string, unknown> {
    return this.toJSONObject(true);
  }

  verifyProofs(
    pk: ECPublicKey,
    outcomeCallback?: (eaNum: number, choiceNum: number | null, result: boolean, choice: ECCiphertext | null) => void
  ): boolean {
    if (!this.election) return false;
    const expectedHash = this.election.get_hash();
    if (this.election_hash !== expectedHash || this.election_uuid !== this.election.uuid) {
      return false;
    }
    if (this.encrypted_answers.length !== this.election.questions.length) {
      return false;
    }

    const zeroOrOne = [0, 1];
    let valid = true;

    for (let eaNum = 0; eaNum < this.encrypted_answers.length; eaNum++) {
      const encAnswer = this.encrypted_answers[eaNum];
      const question = this.election.questions[eaNum];
      const numAnswers = question.answers.length;
      if (encAnswer.choices.length !== numAnswers || encAnswer.individual_proofs.length !== numAnswers) {
        return false;
      }

      const max = question.max;
      const min = question.min ?? 0;
      let overallSum = pk.identityCiphertext();

      for (let choiceNum = 0; choiceNum < numAnswers; choiceNum++) {
        const choice = encAnswer.choices[choiceNum];
        choice.pk = pk;
        const memberOk = choice.checkGroupMembership(pk);
        const proofOk =
          memberOk &&
          choice.verifyDisjunctiveProof(
            zeroOrOne, encAnswer.individual_proofs[choiceNum], expectedHash, eaNum, choiceNum
          );
        if (outcomeCallback) outcomeCallback(eaNum, choiceNum, proofOk, choice);
        valid = valid && proofOk;
        if (max !== null && max !== undefined) {
          overallSum = overallSum.multiply(choice);
        }
      }

      if (max !== null && max !== undefined) {
        const plaintexts = rangeInts(min, max);
        const overallOk = overallSum.verifyDisjunctiveProof(
          plaintexts, encAnswer.overall_proof, expectedHash, eaNum, null
        );
        if (outcomeCallback) outcomeCallback(eaNum, null, overallOk, null);
        valid = valid && overallOk;
      } else {
        const approvalOk = encAnswer.overall_proof === null;
        if (!approvalOk && outcomeCallback) outcomeCallback(eaNum, null, false, null);
        valid = valid && approvalOk;
      }
    }

    return valid;
  }

  static fromJSONObject(d: Record<string, unknown> | null, election: Election): EncryptedVote | null {
    if (d === null || d === undefined) return null;
    const ev = new EncryptedVote(election, null);
    if (!Array.isArray(d.answers)) throw new Error('EncryptedVote answers must be an array');
    ev.encrypted_answers = d.answers.map((ea) =>
      EncryptedAnswer.fromJSONObject(ea as Record<string, unknown>, election)
    );
    if (typeof d.election_hash !== 'string' || typeof d.election_uuid !== 'string') {
      throw new Error('EncryptedVote election_hash and election_uuid must be strings');
    }
    ev.election_hash = d.election_hash;
    ev.election_uuid = d.election_uuid;
    return ev;
  }

  static fromEncryptedAnswers(election: Election, encAnswers: EncryptedAnswer[]): EncryptedVote {
    const ev = new EncryptedVote(election, null);
    ev.encrypted_answers = encAnswers.slice();
    return ev;
  }
}

export class Tally {
  readonly isEC = true;
  tally: ECCiphertext[][];
  num_tallied: number;

  constructor(rawTally: ECCiphertext[][], numTallied: number) {
    this.tally = rawTally;
    this.num_tallied = numTallied;
  }

  toJSONObject(): { num_tallied: number; tally: Array<Array<{ alpha: string; beta: string }>> } {
    return {
      num_tallied: this.num_tallied,
      tally: this.tally.map((q) => q.map((a) => a.toJSONObject())),
    };
  }

  static fromJSONObject(d: { num_tallied: number; tally: unknown[][] }, publicKey: ECPublicKey): Tally {
    const rawTally = d.tally.map((q) =>
      q.map((a) => ECCiphertext.fromJSONObject(a, publicKey.curve, publicKey))
    );
    return new Tally(rawTally, d.num_tallied);
  }
}

export class Trustee {
  readonly isEC = true;
  uuid: string;
  email?: string;
  name?: string;
  public_key: ECPublicKey;
  public_key_hash: string;
  pok: ECDLogProof;
  decryption_factors: ECPoint[][] | null;
  decryption_proofs: ECZKProof[][] | null;

  constructor(
    uuid: string,
    publicKey: ECPublicKey,
    publicKeyHash: string,
    pok: ECDLogProof,
    decryptionFactors: ECPoint[][] | null,
    decryptionProofs: ECZKProof[][] | null,
    email?: string
  ) {
    this.uuid = uuid;
    this.public_key = publicKey;
    this.public_key_hash = publicKeyHash;
    this.pok = pok;
    this.decryption_factors = decryptionFactors;
    this.decryption_proofs = decryptionProofs;
    this.email = email;
  }

  static fromJSONObject(d: Record<string, unknown>, curve: CurveName): Trustee {
    const pk = ECPublicKey.fromJSONObject(d.public_key, curve);
    const pok = ECDLogProof.fromJSONObject(d.pok, curve);
    const factors = Array.isArray(d.decryption_factors)
      ? (d.decryption_factors as unknown[][]).map((q) =>
          q.map((f) => {
            if (typeof f !== 'string') {
              throw new Error('Trustee decryption factor entries must be strings');
            }
            return ECPoint.decode(curve, f);
          })
        )
      : null;
    const proofs = Array.isArray(d.decryption_proofs)
      ? (d.decryption_proofs as unknown[][]).map((q) => q.map((p) => ECZKProof.fromJSONObject(p, curve)))
      : null;
    return new Trustee(
      String(d.uuid),
      pk,
      String(d.public_key_hash),
      pok,
      factors,
      proofs,
      d.email !== undefined ? String(d.email) : undefined
    );
  }
}
