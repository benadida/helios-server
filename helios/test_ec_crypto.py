"""
Comprehensive test suite for Elliptic-Curve ElGamal migration
(docs/design-plans/2026-12-30-ec-crypto-migration.md).

Covers acceptance criteria ec-crypto-migration.AC1 through AC6.
"""

import json
import math
import sys
import types
import uuid

from django.conf import settings
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

import helios.datatypes as datatypes
import helios.models as models
import helios.utils as utils
import helios.views as views
from helios.crypto import algs, ec, elgamal
from helios.crypto import utils as crypto_utils
from helios.tests import run_queued_tasks
from helios.workflows import homomorphic
from helios_auth import models as auth_models


CURVES = ('P-384', 'P-521')
DATATYPES = {
  'P-384': '2026/p384/Election',
  'P-521': '2026/p521/Election',
}


def sample_questions():
  return [
    {
      'answer_urls': [None, None, None],
      'answers': ['Alice', 'Bob', 'Carol'],
      'choice_type': 'approval',
      'max': 1,
      'min': 0,
      'question': 'Who should be president?',
      'result_type': 'absolute',
      'short_name': 'President',
      'tally_type': 'homomorphic',
    },
    {
      'answer_urls': [None, None],
      'answers': ['Yes', 'No'],
      'choice_type': 'approval',
      'max': None,
      'min': 0,
      'question': 'Approve measure?',
      'result_type': 'absolute',
      'short_name': 'Measure',
      'tally_type': 'homomorphic',
    },
  ]


class ECCryptoPrimitiveTests(TestCase):
  """Tests for ec-crypto-migration.AC1, AC2 (crypto), AC3, and AC4.3."""

  def test_ac1_1_additive_homomorphism(self):
    for curve in CURVES:
      with self.subTest(curve=curve):
        spec = ec.CURVES[curve]
        kp = ec.ECCryptosystem(curve).generate_keypair()
        for m1, m2 in ((0, 0), (0, 1), (1, 0), (1, 1), (3, 7)):
          r1 = ec.random_nonzero_scalar(curve)
          r2 = ec.random_nonzero_scalar(curve)
          c1 = kp.pk.encrypt_with_r(m1, r1)
          c2 = kp.pk.encrypt_with_r(m2, r2)
          c_sum = c1 * c2
          r_sum = (r1 + r2) % spec.n
          expected = kp.pk.encrypt_with_r(m1 + m2, r_sum)
          self.assertEqual(c_sum, expected)

  def test_ac1_2_multi_trustee_key_homomorphism(self):
    for curve in CURVES:
      with self.subTest(curve=curve):
        kps = [ec.ECCryptosystem(curve).generate_keypair() for _ in range(3)]
        combined_pk = kps[0].pk * kps[1].pk * kps[2].pk
        combined_pk.validate()

        ct = combined_pk.encrypt(1)
        factors = [kp.sk.decryption_factor(ct) for kp in kps]
        G = ec.ECPoint.generator(curve)

        # All k factors decrypt to 1*G
        self.assertEqual(ct.decrypt(factors, combined_pk), G)

        # Any k - 1 factors do not decrypt to 1*G
        for omit in range(3):
          subset = [f for i, f in enumerate(factors) if i != omit]
          self.assertNotEqual(ct.decrypt(subset, combined_pk), G)

  def test_ac1_5_rejects_mismatched_pk_or_curve_addition(self):
    kp_a = ec.ECCryptosystem('P-384').generate_keypair()
    kp_b = ec.ECCryptosystem('P-384').generate_keypair()
    kp_521 = ec.ECCryptosystem('P-521').generate_keypair()

    c_a = kp_a.pk.encrypt(1)
    c_b = kp_b.pk.encrypt(1)
    c_521 = kp_521.pk.encrypt(1)

    with self.assertRaises(ValueError):
      _ = c_a * c_b
    with self.assertRaises(ValueError):
      _ = c_a * c_521

  def test_nist_standard_base_point_and_order(self):
    # Official published RFC 5903 test vectors:
    # Section 8.2 (Group 20 = NIST P-384) and Section 8.3 (Group 21 = NIST P-521)
    rfc5903_vectors = {
      'P-384': (
        0x099F3C7034D4A2C699884D73A375A67F7624EF7C6B3C0F160647B67414DCE655E35B538041E649EE3FAEF896783AB194,
        0x667842D7D180AC2CDE6F74F37551F55755C7645C20EF73E31634FE72B4C55EE6DE3AC808ACB4BDB4C88732AEE95F41AA,
        0x9482ED1FC0EEB9CAFC4984625CCFC23F65032149E0E144ADA024181535A0F38EEB9FCFF3C2C947DAE69B4C634573A81C,
      ),
      'P-521': (
        0x0037ADE9319A89F4DABDB3EF411AACCCA5123C61ACAB57B5393DCE47608172A095AA85A30FE1C2952C6771D937BA9777F5957B2639BAB072462F68C27A57382D4A52,
        0x0015417E84DBF28C0AD3C278713349DC7DF153C897A1891BD98BAB4357C9ECBEE1E3BF42E00B8E380AEAE57C2D107564941885942AF5A7F4601723C4195D176CED3E,
        0x017CAE20B6641D2EEB695786D8C946146239D099E18E1D5A514C739D7CB4A10AD8A788015AC405D7799DC75E7B7D5B6CF2261A6A7F1507438BF01BEB6CA3926F9582,
      ),
    }
    for curve in CURVES:
      with self.subTest(curve=curve):
        spec = ec.CURVES[curve]
        G = ec.ECPoint.generator(curve)
        O = ec.ECPoint.identity(curve)
        # Base point satisfies y^2 = x^3 - 3x + b (mod p)
        lhs = (spec.gy * spec.gy) % spec.p
        rhs = (pow(spec.gx, 3, spec.p) - 3 * spec.gx + spec.b) % spec.p
        self.assertEqual(lhs, rhs)
        # n * G == O and (n - 1) * G == -G
        self.assertEqual(G.mul(spec.n), O)
        self.assertEqual(G.mul(spec.n - 1), -G)
        # 2 * G == G + G and 3 * G == G + G + G
        self.assertEqual(G.mul(2), G + G)
        self.assertEqual(G.mul(3), G + G + G)
        # Published RFC 5903 k * G == (gix, giy)
        k, exp_x, exp_y = rfc5903_vectors[curve]
        pt = G.mul(k)
        self.assertEqual(pt.x, exp_x)
        self.assertEqual(pt.y, exp_y)
        # Round-trip through canonical compressed base64url encoding
        decoded = ec.ECPoint.decode(curve, pt.encode())
        self.assertEqual(decoded, pt)
        self.assertEqual(decoded.x, exp_x)
        self.assertEqual(decoded.y, exp_y)

  def test_ac2_1_ac2_3_ac2_4_ac2_5_proof_soundness_and_replay_rejection(self):
    for curve in CURVES:
      with self.subTest(curve=curve):
        spec = ec.CURVES[curve]
        kp1 = ec.ECCryptosystem(curve).generate_keypair()
        kp2 = ec.ECCryptosystem(curve).generate_keypair()
        ehash = 'election-hash-A'

        # Key proof: valid verifies, wrong election/trustee/key rejected
        pok = kp1.sk.prove_sk('elec-1', 'trustee-1')
        self.assertTrue(kp1.pk.verify_sk_proof(pok, 'elec-1', 'trustee-1'))
        self.assertFalse(kp1.pk.verify_sk_proof(pok, 'elec-2', 'trustee-1'))
        self.assertFalse(kp1.pk.verify_sk_proof(pok, 'elec-1', 'trustee-2'))
        self.assertFalse(kp2.pk.verify_sk_proof(pok, 'elec-1', 'trustee-1'))

        # Choice disjunctive proof: valid verifies, replay/tamper rejected
        ct, r = kp1.pk.encrypt_return_r(1)
        ct2, _ = kp1.pk.encrypt_return_r(1)
        proof = ct.generate_disjunctive_encryption_proof([0, 1], 1, r, ehash, 0, answer_index=1)
        self.assertTrue(ct.verify_disjunctive_encryption_proof([0, 1], proof, ehash, 0, answer_index=1))
        # Replay against different election hash, question, answer, ciphertext, public key
        self.assertFalse(ct.verify_disjunctive_encryption_proof([0, 1], proof, 'election-hash-B', 0, answer_index=1))
        self.assertFalse(ct.verify_disjunctive_encryption_proof([0, 1], proof, ehash, 1, answer_index=1))
        self.assertFalse(ct.verify_disjunctive_encryption_proof([0, 1], proof, ehash, 0, answer_index=0))
        self.assertFalse(ct.verify_disjunctive_encryption_proof([0, 1], proof, ehash, 0, answer_index=None))
        self.assertFalse(ct2.verify_disjunctive_encryption_proof([0, 1], proof, ehash, 0, answer_index=1))
        ct_other_pk = ec.ECCiphertext(ct.alpha, ct.beta, pk=kp2.pk, curve=curve)
        self.assertFalse(ct_other_pk.verify_disjunctive_encryption_proof([0, 1], proof, ehash, 0, answer_index=1))

        # AC2.4: tampered challenge sum rejected
        bad_proof = ec.ECZKDisjunctiveProof(
          proofs=[
            ec.ECZKProof("", (proof.proofs[0].challenge + 1) % spec.n, proof.proofs[0].response, curve=curve),
            proof.proofs[1],
          ],
          curve=curve,
        )
        self.assertFalse(ct.verify_disjunctive_encryption_proof([0, 1], bad_proof, ehash, 0, answer_index=1))

        # Decryption factor proof: valid verifies, wrong factor/position/key rejected
        df, dp = kp1.sk.decryption_factor_and_proof(ct, ehash, 0, 1)
        self.assertTrue(kp1.pk.verify_decryption_factor(ct, df, dp, ehash, 0, 1))
        self.assertFalse(kp1.pk.verify_decryption_factor(ct, df + ec.ECPoint.generator(curve), dp, ehash, 0, 1))
        self.assertFalse(kp1.pk.verify_decryption_factor(ct, df, dp, 'election-hash-B', 0, 1))
        self.assertFalse(kp1.pk.verify_decryption_factor(ct, df, dp, ehash, 1, 1))
        self.assertFalse(kp1.pk.verify_decryption_factor(ct, df, dp, ehash, 0, 0))
        self.assertFalse(kp2.pk.verify_decryption_factor(ct, df, dp, ehash, 0, 1))

        # AC2.5 edge case: identity alpha with non-identity decryption factor rejected
        id_ct = kp1.pk.identity_ciphertext()
        id_df, id_dp = kp1.sk.decryption_factor_and_proof(id_ct, ehash, 0, 0)
        self.assertTrue(id_df.is_identity)
        self.assertTrue(kp1.pk.verify_decryption_factor(id_ct, id_df, id_dp, ehash, 0, 0))
        self.assertFalse(kp1.pk.verify_decryption_factor(id_ct, ec.ECPoint.generator(curve), id_dp, ehash, 0, 0))

  def test_ac2_6_compact_proof_empty_commitment_strictness(self):
    for curve in CURVES:
      with self.subTest(curve=curve):
        kp = ec.ECCryptosystem(curve).generate_keypair()
        pok = kp.sk.prove_sk('e1', 't1')
        pok_dict = pok.to_dict()
        self.assertEqual(pok_dict['commitment'], "")
        self.assertEqual(set(pok_dict.keys()), {'commitment', 'challenge', 'response'})

        for bad_dict in (
          {'challenge': pok_dict['challenge'], 'response': pok_dict['response']},
          {'commitment': None, 'challenge': pok_dict['challenge'], 'response': pok_dict['response']},
          {'commitment': 'AA', 'challenge': pok_dict['challenge'], 'response': pok_dict['response']},
          {'commitment': {'A': 'AA', 'B': 'AA'}, 'challenge': pok_dict['challenge'], 'response': pok_dict['response']},
        ):
          with self.assertRaises(ValueError):
            ec.ECDLogProof.from_dict(bad_dict, curve)
          with self.assertRaises(ValueError):
            ec.ECZKProof.from_dict(bad_dict, curve)

        # In-memory mutated commitment is also rejected by verify
        pok.commitment = 'nonempty'
        self.assertFalse(kp.pk.verify_sk_proof(pok, 'e1', 't1'))
        pok.commitment = None
        self.assertFalse(kp.pk.verify_sk_proof(pok, 'e1', 't1'))

  def test_ac2_7_disjunctive_proof_branch_indistinguishability(self):
    # Verify structure, field widths, and chi-squared homogeneity of the top 8 bits
    # of each sub-proof's challenge and response across real branch positions 0 and 1
    # over 2,000 runs on both P-384 and P-521.
    # For 16 bins (df = 15), critical value at p = 1e-6 is ~52.6; any range bias
    # (like missing the top 5.6% slice) blows past 500+.
    n_bins = 16
    for curve in CURVES:
      with self.subTest(curve=curve):
        spec = ec.CURVES[curve]
        shift = spec.n.bit_length() - 8
        kp = ec.ECCryptosystem(curve).generate_keypair()

        # 4 values tracked: [sub0.c, sub0.s, sub1.c, sub1.s], binned across 16 bins
        hist = {0: [[0] * n_bins for _ in range(4)], 1: [[0] * n_bins for _ in range(4)]}
        n_runs = 2000
        for run in range(n_runs):
          real_idx = run & 1
          ct, r = kp.pk.encrypt_return_r(real_idx)
          proof = ct.generate_choice_proof([0, 1], real_idx, r, 'ehash', 0, 0)
          if run < 10:
            d = proof.to_dict()
            self.assertEqual(len(d), 2)
            for sp in d:
              self.assertEqual(sp['commitment'], '')
              self.assertEqual(len(sp['challenge']), spec.scalar_b64_len)
              self.assertEqual(len(sp['response']), spec.scalar_b64_len)
          vals = [
            proof.proofs[0].challenge >> shift,
            proof.proofs[0].response >> shift,
            proof.proofs[1].challenge >> shift,
            proof.proofs[1].response >> shift,
          ]
          for k in range(4):
            hist[real_idx][k][vals[k] >> 4] += 1

        # Two-sample chi-squared test of homogeneity between real_idx=0 and real_idx=1
        for k in range(4):
          chi2 = 0.0
          for b in range(n_bins):
            o0 = hist[0][k][b]
            o1 = hist[1][k][b]
            if o0 + o1 > 0:
              chi2 += ((o0 - o1) ** 2) / (o0 + o1)
          self.assertLess(chi2, 60.0, "Top-8-bit distribution depends on real branch (%s, field %d, chi2=%.2f)" % (curve, k, chi2))

  def test_ac3_1_ac3_2_ac3_3_strict_decoding_and_identity_rules(self):
    for curve in CURVES:
      with self.subTest(curve=curve):
        spec = ec.CURVES[curve]
        other_curve = 'P-521' if curve == 'P-384' else 'P-384'
        G = ec.ECPoint.generator(curve)
        O = ec.ECPoint.identity(curve)

        # AC3.3: identity round-trips only as "AA"
        self.assertEqual(O.encode(), 'AA')
        self.assertEqual(ec.ECPoint.decode(curve, 'AA'), O)
        for bad_id in ('AB', 'AC', 'AA==', ec.b64url_encode(b'\x00' * spec.point_byte_len)):
          with self.assertRaises(ValueError):
            ec.ECPoint.decode(curve, bad_id)

        # AC3.1: off-curve point
        off_x = 1
        while True:
          rhs = (pow(off_x, 3, spec.p) - 3 * off_x + spec.b) % spec.p
          y = pow(rhs, (spec.p + 1) // 4, spec.p)
          if (y * y) % spec.p != rhs:
            break
          off_x += 1
        off_curve_b64 = ec.b64url_encode(bytes([0x02]) + off_x.to_bytes(spec.coord_len, 'big'))
        with self.assertRaises(ValueError):
          ec.ECPoint.decode(curve, off_curve_b64)

        # x >= p (including x == p and P-521 x + p)
        x_eq_p = ec.b64url_encode(bytes([0x02]) + spec.p.to_bytes(spec.coord_len, 'big'))
        with self.assertRaises(ValueError):
          ec.ECPoint.decode(curve, x_eq_p)
        if curve == 'P-521':
          x_plus_p = spec.gx + spec.p
          if x_plus_p < (1 << (spec.coord_len * 8)):
            with self.assertRaises(ValueError):
              ec.ECPoint.decode(curve, ec.b64url_encode(bytes([0x02]) + x_plus_p.to_bytes(spec.coord_len, 'big')))

        # Wrong curve / wrong length
        with self.assertRaises(ValueError):
          ec.ECPoint.decode(curve, ec.ECPoint.generator(other_curve).encode())

        # Uncompressed prefix 0x04
        with self.assertRaises(ValueError):
          ec.ECPoint.decode(curve, ec.b64url_encode(bytes([0x04]) + G.to_bytes()[1:]))

        # Non-canonical base64url: padded, standard alphabet, trailing bits
        g_b64 = G.encode()
        with self.assertRaises(ValueError):
          ec.ECPoint.decode(curve, g_b64 + '==')
        with self.assertRaises(ValueError):
          ec.ECPoint.decode(curve, g_b64[:-1] + '+')
        with self.assertRaises(ValueError):
          ec.ECPoint.decode(curve, g_b64[:-1] + '/')
        alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
        bad_trailing = g_b64[:-1] + alphabet[alphabet.index(g_b64[-1]) ^ 1]
        with self.assertRaises(ValueError):
          ec.ECPoint.decode(curve, bad_trailing)

        # Scalars outside [0, n) and unhashable curve names raise ValueError (not TypeError)
        with self.assertRaises(ValueError):
          ec.get_curve([])
        with self.assertRaises(ValueError):
          ec.decode_scalar(curve, ec.b64url_encode(spec.n.to_bytes(spec.coord_len, 'big')))
        with self.assertRaises(ValueError):
          ec.encode_scalar(curve, -1)
        with self.assertRaises(ValueError):
          ec.encode_scalar(curve, spec.n)

        # AC3.2: identity rejected as trustee key, combined key, and ballot choice alpha
        with self.assertRaises(ValueError):
          ec.ECPublicKey.from_dict({'curve': curve, 'y': 'AA'}, expected_curve=curve)

        kp = ec.ECCryptosystem(curve).generate_keypair()
        cancel_pk = ec.ECPublicKey(curve=curve, y=-kp.pk.y)
        combined = kp.pk * cancel_pk
        self.assertTrue(combined.y.is_identity)
        with self.assertRaises(ValueError):
          combined.validate()

        id_alpha_ct = ec.ECCiphertext(alpha=O, beta=G, pk=kp.pk, curve=curve)
        self.assertFalse(id_alpha_ct.check_group_membership(kp.pk))

  def test_ac4_3_p384_choice_plus_proof_size(self):
    kp = ec.ECCryptosystem('P-384').generate_keypair()
    ct, r = kp.pk.encrypt_return_r(1)
    proof = ct.generate_disjunctive_encryption_proof([0, 1], 1, r, 'ehash', 0, answer_index=0)
    c_dict = ct.to_dict()
    p_list = proof.to_dict()
    total = (
      len(c_dict['alpha'])
      + len(c_dict['beta'])
      + sum(len(sp['commitment']) + len(sp['challenge']) + len(sp['response']) for sp in p_list)
    )
    self.assertLessEqual(total, 388)
    self.assertEqual(total, 388)


class StorageAndLegacyCompatibilityTests(TestCase):
  """Tests for Phase A and ec-crypto-migration.AC5.2 (legacy fixture round-trip)."""

  fixtures = ['legacy-data.json']

  def test_ac5_2_legacy_fields_load_identically_and_untouched_save_preserves_bytes(self):
    election = models.Election.objects.first()
    self.assertIsNotNone(election)
    self.assertEqual(election.datatype, 'legacy/Election')
    trustee = models.Trustee.objects.filter(election=election).first()
    voter = models.Voter.objects.filter(election=election).exclude(vote=None).first()
    cast_vote = models.CastVote.objects.filter(voter=voter).first()

    # Record raw DB text before loading/saving
    with connection.cursor() as cur:
      cur.execute("SELECT public_key, private_key, encrypted_tally FROM helios_election WHERE id = %s", [election.id])
      raw_election = cur.fetchone()
      cur.execute("SELECT public_key, secret_key, pok, decryption_factors, decryption_proofs FROM helios_trustee WHERE id = %s", [trustee.id])
      raw_trustee = cur.fetchone()
      cur.execute("SELECT vote FROM helios_voter WHERE id = %s", [voter.id])
      raw_voter = cur.fetchone()
      cur.execute("SELECT vote FROM helios_castvote WHERE id = %s", [cast_vote.id])
      raw_cast_vote = cur.fetchone()

    # Save untouched objects (without reading their crypto fields) and verify exact byte preservation
    e_fresh = models.Election.objects.get(id=election.id)
    e_fresh.name = e_fresh.name
    e_fresh.save()

    t_fresh = models.Trustee.objects.get(id=trustee.id)
    t_fresh.save()

    v_fresh = models.Voter.objects.get(id=voter.id)
    v_fresh.save()

    cv_fresh = models.CastVote.objects.get(id=cast_vote.id)
    cv_fresh.save()

    with connection.cursor() as cur:
      cur.execute("SELECT public_key, private_key, encrypted_tally FROM helios_election WHERE id = %s", [election.id])
      self.assertEqual(cur.fetchone(), raw_election)
      cur.execute("SELECT public_key, secret_key, pok, decryption_factors, decryption_proofs FROM helios_trustee WHERE id = %s", [trustee.id])
      self.assertEqual(cur.fetchone(), raw_trustee)
      cur.execute("SELECT vote FROM helios_voter WHERE id = %s", [voter.id])
      self.assertEqual(cur.fetchone(), raw_voter)
      cur.execute("SELECT vote FROM helios_castvote WHERE id = %s", [cast_vote.id])
      self.assertEqual(cur.fetchone(), raw_cast_vote)

    # Reading every crypto field produces the exact legacy classes
    self.assertIsInstance(e_fresh.public_key, elgamal.PublicKey)
    self.assertIsInstance(e_fresh.encrypted_tally, homomorphic.Tally)
    self.assertEqual(e_fresh.encrypted_tally.datatype, 'legacy/Tally')
    self.assertIsInstance(t_fresh.public_key, elgamal.PublicKey)
    self.assertIsInstance(t_fresh.secret_key, elgamal.SecretKey)
    self.assertIsInstance(t_fresh.pok, elgamal.DLogProof)
    self.assertIsInstance(v_fresh.vote, homomorphic.EncryptedVote)
    self.assertEqual(v_fresh.vote.datatype, 'legacy/EncryptedVote')
    self.assertIsInstance(cv_fresh.vote, homomorphic.EncryptedVote)
    self.assertTrue(t_fresh.verify_decryption_proofs())

  def test_phase_a_factory_family_isolation(self):
    # Exercise the family factory by registering a second distinct family under a
    # test-only module name and confirming class and .datatype isolation.
    from helios.datatypes.factory import build_ec_family
    mod_name = 'helios.datatypes._test_p384_copy'
    mod = types.ModuleType(mod_name)
    mod.__dict__.update(build_ec_family('_test_p384_copy', 'P-384'))
    sys.modules[mod_name] = mod
    try:
      copy_pk_cls = datatypes.get_class('_test_p384_copy/EGPublicKey')
      prod_pk_cls = datatypes.get_class('2026/p384/EGPublicKey')
      p521_pk_cls = datatypes.get_class('2026/p521/EGPublicKey')
      self.assertIsNot(copy_pk_cls, prod_pk_cls)
      self.assertIsNot(prod_pk_cls, p521_pk_cls)
      self.assertEqual(copy_pk_cls.datatype, '_test_p384_copy/EGPublicKey')
      self.assertEqual(prod_pk_cls.datatype, '2026/p384/EGPublicKey')
      self.assertEqual(p521_pk_cls.datatype, '2026/p521/EGPublicKey')

      kp = ec.ECCryptosystem('P-384').generate_keypair()
      d1 = datatypes.LDObject.instantiate(kp.pk, datatype='_test_p384_copy/EGPublicKey').toDict()
      d2 = datatypes.LDObject.instantiate(kp.pk, datatype='2026/p384/EGPublicKey').toDict()
      self.assertEqual(d1, d2)
    finally:
      sys.modules.pop(mod_name, None)

  def test_m6_nested_list_scheme_mismatch_rejected(self):
    # Saving EC decryption factors/proofs onto a legacy trustee (or legacy onto EC) must raise ValueError.
    legacy_election = models.Election.objects.first()
    legacy_trustee = models.Trustee.objects.filter(election=legacy_election).first()
    legacy_trustee.decryption_factors = [[ec.ECPoint.identity('P-384')]]
    with self.assertRaises(ValueError), transaction.atomic():
      legacy_trustee.save()

    user = auth_models.User.objects.first()
    ec_election = models.Election.objects.create(
      admin=user, uuid=str(uuid.uuid4()), datatype='2026/p384/Election',
      short_name='m6-ec', name='M6 EC', description='d', questions=sample_questions(), openreg=True,
    )
    ec_trustee = models.Trustee.objects.create(
      election=ec_election, uuid=str(uuid.uuid4()), name='T', email='m6@example.com',
    )
    ec_trustee.decryption_factors = [[12345]]
    with self.assertRaises(ValueError), transaction.atomic():
      ec_trustee.save()

  def test_ac5_5_listing_queries_do_not_grow_with_row_count(self):
    user = auth_models.User.objects.first()
    election = models.Election.objects.create(
      admin=user,
      uuid=str(uuid.uuid4()),
      datatype='2026/p384/Election',
      short_name='query-count-test',
      name='Query Count Test',
      description='desc',
      questions=sample_questions(),
      openreg=True,
    )

    def add_trustee(i):
      kp = ec.ECCryptosystem('P-384').generate_keypair()
      t_uuid = str(uuid.uuid4())
      models.Trustee.objects.create(
        election=election,
        uuid=t_uuid,
        name='T%d' % i,
        email='t%d@example.com' % i,
        public_key=kp.pk,
        public_key_hash=crypto_utils.hash_b64(utils.to_json(kp.pk.to_dict())),
        pok=kp.sk.prove_sk(election.uuid, t_uuid),
      )

    add_trustee(1)
    add_trustee(2)
    election.freeze()

    def add_voter_with_votes(i, num_votes=1):
      v = models.Voter.objects.create(
        election=election,
        uuid=str(uuid.uuid4()),
        voter_login_id='v%d' % i,
        voter_name='Voter %d' % i,
        voter_email='v%d@example.com' % i,
      )
      ev = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [1]])
      v.vote = ev
      v.vote_hash = crypto_utils.hash_b64(ev.toJSON())
      v.save()
      for k in range(num_votes):
        ev_k = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [1]])
        models.CastVote.objects.create(
          voter=v,
          vote=ev_k,
          vote_hash=crypto_utils.hash_b64(ev_k.toJSON() + str(i) + str(k)),
        )
      return v

    v0 = add_voter_with_votes(0, num_votes=2)
    add_voter_with_votes(1, num_votes=1)

    def measure_trustees():
      with CaptureQueriesContext(connection) as ctx:
        for t in models.Trustee.get_by_election(election):
          _ = t.public_key
          _ = t.pok
      return len(ctx)

    def measure_voters():
      with CaptureQueriesContext(connection) as ctx:
        for v in models.Voter.get_by_election(election):
          _ = v.vote
      return len(ctx)

    def measure_cast_votes():
      with CaptureQueriesContext(connection) as ctx:
        for cv in models.CastVote.get_by_voter(v0):
          _ = cv.vote
      return len(ctx)

    q_t_small = measure_trustees()
    q_v_small = measure_voters()
    q_cv_small = measure_cast_votes()

    # Add 6 more trustees (unfreeze not needed for Trustee creation), 6 more voters, 6 more cast votes
    for i in range(3, 9):
      add_trustee(i)
    for i in range(2, 8):
      add_voter_with_votes(i, num_votes=1)
    for k in range(2, 8):
      ev_k = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[1], [0]])
      models.CastVote.objects.create(
        voter=v0,
        vote=ev_k,
        vote_hash=crypto_utils.hash_b64(ev_k.toJSON() + 'extra' + str(k)),
      )

    self.assertEqual(measure_trustees(), q_t_small)
    self.assertEqual(measure_voters(), q_v_small)
    self.assertEqual(measure_cast_votes(), q_cv_small)


class ECElectionWorkflowTests(TestCase):
  """Tests for Phase C & E: AC1.3, AC1.4, AC2.2, AC6.1, AC6.2, AC6.3."""

  fixtures = ['users.json']

  def setUp(self):
    self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')

  def _create_frozen_ec_election(self, curve, short_name, extra_external_trustee=True):
    datatype = DATATYPES[curve]
    election = models.Election.objects.create(
      admin=self.user,
      uuid=str(uuid.uuid4()),
      datatype=datatype,
      short_name=short_name,
      name='EC Election %s' % curve,
      description='desc',
      questions=sample_questions(),
      openreg=True,
    )
    # Curve known before any trustee key exists (AC6.2)
    self.assertEqual(election.curve, curve)
    unfrozen_json = election.toJSONDict(complete=True)
    self.assertEqual(unfrozen_json['curve'], curve)
    self.assertIsNone(unfrozen_json['public_key'])

    # Server-held Helios trustee
    election.generate_trustee()

    ext_sk = None
    ext_trustee = None
    if extra_external_trustee:
      kp = ec.ECCryptosystem(curve).generate_keypair()
      ext_sk = kp.sk
      t_uuid = str(uuid.uuid4())
      ext_trustee = models.Trustee.objects.create(
        election=election,
        uuid=t_uuid,
        name='External Trustee',
        email='ext-%s@example.com' % short_name,
        public_key=kp.pk,
        public_key_hash=crypto_utils.hash_b64(utils.to_json(kp.pk.to_dict())),
        pok=kp.sk.prove_sk(election.uuid, t_uuid),
      )

    election.freeze()
    return election, ext_trustee, ext_sk

  def test_ac1_3_ac6_1_end_to_end_election_both_curves(self):
    for curve in CURVES:
      with self.subTest(curve=curve):
        election, ext_trustee, ext_sk = self._create_frozen_ec_election(curve, 'e2e-%s' % curve.lower())

        # Cast 5 ballots yielding counts:
        # Q0: Alice=0, Bob=1, Carol=4 ( wait -> test counts 0, 1, and N=5 across Q0 and Q1!)
        # Q0: [[1], [0], [0], [0], [0]] -> [4, 1, 0]
        # Q1: [[0], [0], [0], [0], [0]] -> [5, 0]  (covers 0, 1, and N=5!)
        ballot_choices = [
          [[1], [0]],
          [[0], [0]],
          [[0], [0]],
          [[0], [0]],
          [[0], [0]],
        ]
        for idx, ans in enumerate(ballot_choices):
          v = models.Voter.objects.create(
            election=election,
            uuid=str(uuid.uuid4()),
            voter_login_id='voter-%s-%d' % (curve, idx),
            voter_name='Voter %d' % idx,
            voter_email='v%d@example.com' % idx,
          )
          ev = homomorphic.EncryptedVote.fromElectionAndAnswers(election, ans)
          cv = models.CastVote.objects.create(
            voter=v,
            vote=ev,
            vote_hash=crypto_utils.hash_b64(ev.toJSON()),
          )
          # Reload from DB and verify & store
          cv_reloaded = models.CastVote.objects.get(id=cv.id)
          self.assertTrue(cv_reloaded.verify_and_store())

        # Tally
        election = models.Election.objects.get(id=election.id)
        election.compute_tally()
        election = models.Election.objects.get(id=election.id)
        self.assertEqual(election.encrypted_tally.num_tallied, 5)

        # Fable M2: incremental Tally.add_vote must not mutate previously snapshotted ciphertext cells
        snap_tally = homomorphic.Tally(election=election)
        v_one = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]])
        v_two = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[1], [0]])
        snap_tally.add_vote(v_one, verify_p=False)
        first_cell = snap_tally.tally[0][0]
        first_alpha_enc = first_cell.alpha.encode()
        snap_tally.add_vote(v_two, verify_p=False)
        self.assertEqual(first_cell.alpha.encode(), first_alpha_enc)
        self.assertNotEqual(snap_tally.tally[0][0].alpha.encode(), first_alpha_enc)

        # Server trustee decrypts
        election.helios_trustee_decrypt()
        helios_trustee = election.get_helios_trustee()
        self.assertTrue(helios_trustee.verify_decryption_proofs())

        # External trustee decrypts
        tally = election.encrypted_tally
        tally.init_election(election)
        factors, proofs = tally.decryption_factors_and_proofs(ext_sk, election_hash=election.compute_hash())
        ext_trustee.decryption_factors = factors
        ext_trustee.decryption_proofs = proofs
        ext_trustee.save()
        ext_reloaded = models.Trustee.objects.get(id=ext_trustee.id)
        self.assertTrue(ext_reloaded.verify_decryption_proofs())

        # Combine decryptions
        election.combine_decryptions()
        election = models.Election.objects.get(id=election.id)
        self.assertEqual(election.result, [[4, 1, 0], [5, 0]])

  def test_ac1_4_empty_tally_serializes_decrypts_to_zero_and_verifies(self):
    for curve in CURVES:
      with self.subTest(curve=curve):
        election, ext_trustee, ext_sk = self._create_frozen_ec_election(curve, 'empty-%s' % curve.lower())

        election.compute_tally()
        election = models.Election.objects.get(id=election.id)
        self.assertEqual(election.encrypted_tally.num_tallied, 0)

        # Helios + external trustee decrypt the empty tally
        election.helios_trustee_decrypt()
        self.assertTrue(election.get_helios_trustee().verify_decryption_proofs())

        tally = election.encrypted_tally
        tally.init_election(election)
        factors, proofs = tally.decryption_factors_and_proofs(ext_sk, election_hash=election.compute_hash())
        ext_trustee.decryption_factors = factors
        ext_trustee.decryption_proofs = proofs
        ext_trustee.save()
        self.assertTrue(models.Trustee.objects.get(id=ext_trustee.id).verify_decryption_proofs())

        election.combine_decryptions()
        election = models.Election.objects.get(id=election.id)
        self.assertEqual(election.result, [[0, 0, 0], [0, 0]])

  def test_ac2_2_rejects_invalid_ballot_plaintexts_and_shapes(self):
    election, _, _ = self._create_frozen_ec_election('P-384', 'invalid-ballots', extra_external_trustee=False)
    pk = election.public_key
    ehash = election.compute_hash()

    # 1. Choice encrypting 2 with an attempted forged proof over [0, 1] is rejected
    vote = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]])
    c_two, r_two = pk.encrypt_return_r(2)
    # Attempt to construct a disjunctive proof for c_two claiming real_index=1 (i.e. m=1, which is false since m=2)
    forged_proof = c_two.generate_choice_proof([0, 1], 1, r_two, ehash, 0, 0)
    vote.encrypted_answers[0].choices[0] = c_two
    vote.encrypted_answers[0].individual_proofs[0] = forged_proof
    self.assertFalse(vote.verify(election))

    # H2: non-string election_hash / election_uuid rejected at decode and in verify()
    raw_vote_dict = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]]).ld_object.toDict()
    for bad_val in (None, 123, ['x']):
      d_bad_hash = dict(raw_vote_dict, election_hash=bad_val)
      with self.assertRaises(ValueError):
        datatypes.LDObject.fromDict(d_bad_hash, type_hint='2026/p384/EncryptedVote')
      d_bad_uuid = dict(raw_vote_dict, election_uuid=bad_val)
      with self.assertRaises(ValueError):
        datatypes.LDObject.fromDict(d_bad_uuid, type_hint='2026/p384/EncryptedVote')

      v_mem = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]])
      v_mem.election_hash = bad_val
      self.assertFalse(v_mem.verify(election))
      v_mem2 = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]])
      v_mem2.election_uuid = bad_val
      self.assertFalse(v_mem2.verify(election))

    # 2. Question total outside min..max (two selections when max=1)
    vote_over = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]])
    # Replace choice 1 with a valid encryption of 1 + valid 0/1 proof for answer 1, leaving overall_proof invalid
    c1, r1 = pk.encrypt_return_r(1)
    p1 = c1.generate_disjunctive_encryption_proof([0, 1], 1, r1, ehash, 0, answer_index=1)
    vote_over.encrypted_answers[0].choices[1] = c1
    vote_over.encrypted_answers[0].individual_proofs[1] = p1
    self.assertFalse(vote_over.verify(election))

    # 3. Wrong choice count, proof count, sub-proof count, or missing/extra overall proof
    v_fewer_choices = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]])
    v_fewer_choices.encrypted_answers[0].choices.pop()
    self.assertFalse(v_fewer_choices.verify(election))

    v_fewer_proofs = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]])
    v_fewer_proofs.encrypted_answers[0].individual_proofs.pop()
    self.assertFalse(v_fewer_proofs.verify(election))

    v_bad_subproofs = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]])
    v_bad_subproofs.encrypted_answers[0].individual_proofs[0].proofs.append(
      v_bad_subproofs.encrypted_answers[0].individual_proofs[0].proofs[0]
    )
    self.assertFalse(v_bad_subproofs.verify(election))

    v_missing_overall = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]])
    v_missing_overall.encrypted_answers[0].overall_proof = None
    self.assertFalse(v_missing_overall.verify(election))

    v_extra_overall = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[0], [0]])
    v_extra_overall.encrypted_answers[1].overall_proof = v_extra_overall.encrypted_answers[0].overall_proof
    self.assertFalse(v_extra_overall.verify(election))

  def test_ac6_2_immutability_and_cross_scheme_cross_curve_rejection(self):
    e384, _, _ = self._create_frozen_ec_election('P-384', 'cross-384', extra_external_trustee=False)
    e521, _, _ = self._create_frozen_ec_election('P-521', 'cross-521', extra_external_trustee=False)

    # Election datatype cannot be mutated after creation
    e384.datatype = '2026/p521/Election'
    with self.assertRaises(ValueError):
      e384.save()
    e384.refresh_from_db()
    self.assertEqual(e384.datatype, '2026/p384/Election')

    # Cross-curve ballot rejected by verify() and by LDObjectField save
    vote521 = homomorphic.EncryptedVote.fromElectionAndAnswers(e521, [[0], [0]])
    self.assertFalse(vote521.verify(e384))
    voter384 = models.Voter.objects.create(election=e384, uuid=str(uuid.uuid4()), voter_login_id='v384')
    voter384.vote = vote521
    with self.assertRaises(ValueError), transaction.atomic():
      voter384.save()

    # Cross-curve trustee key rejected by LDObjectField save
    kp521 = ec.ECCryptosystem('P-521').generate_keypair()
    bad_t = models.Trustee(election=e384, uuid=str(uuid.uuid4()), name='Bad', email='bad@example.com')
    bad_t.public_key = kp521.pk
    with self.assertRaises(ValueError), transaction.atomic():
      bad_t.save()

    # Legacy key rejected on curve election
    kp_leg = views.ELGAMAL_PARAMS.generate_keypair()
    bad_t2 = models.Trustee(election=e384, uuid=str(uuid.uuid4()), name='Bad2', email='bad2@example.com')
    bad_t2.public_key = kp_leg.pk
    with self.assertRaises(ValueError), transaction.atomic():
      bad_t2.save()

    # Canceling trustee keys producing identity combined key rejected at freeze()
    e_cancel = models.Election.objects.create(
      admin=self.user,
      uuid=str(uuid.uuid4()),
      datatype='2026/p384/Election',
      short_name='cancel-keys',
      name='Cancel Keys',
      description='desc',
      questions=sample_questions(),
      openreg=True,
    )
    kp1 = ec.ECCryptosystem('P-384').generate_keypair()
    spec = ec.CURVES['P-384']
    x2 = (spec.n - kp1.sk.x) % spec.n
    pk2 = ec.ECPublicKey('P-384', ec.ECPoint.generator('P-384').mul(x2))
    sk2 = ec.ECSecretKey('P-384', x2, pk2)
    t1_uuid, t2_uuid = str(uuid.uuid4()), str(uuid.uuid4())
    models.Trustee.objects.create(
      election=e_cancel, uuid=t1_uuid, name='T1', email='t1@c.com',
      public_key=kp1.pk, public_key_hash=crypto_utils.hash_b64(utils.to_json(kp1.pk.to_dict())),
      pok=kp1.sk.prove_sk(e_cancel.uuid, t1_uuid),
    )
    models.Trustee.objects.create(
      election=e_cancel, uuid=t2_uuid, name='T2', email='t2@c.com',
      public_key=pk2, public_key_hash=crypto_utils.hash_b64(utils.to_json(pk2.to_dict())),
      pok=sk2.prove_sk(e_cancel.uuid, t2_uuid),
    )
    with self.assertRaises(ValueError):
      e_cancel.freeze()

  def test_ac6_3_default_setting_for_creation_and_copy(self):
    self.assertEqual(settings.HELIOS_DEFAULT_ELECTION_DATATYPE, '2026/p384/Election')

    # Log in as admin user
    session = self.client.session
    session['user'] = {'type': self.user.user_type, 'user_id': self.user.user_id}
    session['csrf_token'] = 'test-csrf'
    session.save()

    for expected_dt, sname in (
      ('2026/p384/Election', 'created-p384'),
      ('2026/p521/Election', 'created-p521'),
      ('legacy/Election', 'created-legacy'),
    ):
      with override_settings(HELIOS_DEFAULT_ELECTION_DATATYPE=expected_dt):
        resp = self.client.post('/helios/elections/new', {
          'short_name': sname,
          'name': 'Name ' + sname,
          'description': 'Desc',
          'election_type': 'election',
          'use_voter_aliases': '0',
          'use_advanced_audit_features': '1',
          'private_p': 'False',
          'csrf_token': 'test-csrf',
        })
        self.assertEqual(resp.status_code, 302)
        el = models.Election.objects.get(short_name=sname)
        self.assertEqual(el.datatype, expected_dt)

    # Copying a legacy election takes the current default setting (P-384)
    legacy_el = models.Election.objects.get(short_name='created-legacy')
    with override_settings(HELIOS_DEFAULT_ELECTION_DATATYPE='2026/p384/Election'):
      resp = self.client.post('/helios/elections/%s/copy' % legacy_el.uuid, {'csrf_token': 'test-csrf'})
      self.assertEqual(resp.status_code, 302)
      copied = models.Election.objects.filter(name='Copy of Name created-legacy').first()
      self.assertIsNotNone(copied)
      self.assertEqual(copied.datatype, '2026/p384/Election')
      self.assertEqual(copied.curve, 'P-384')

  def test_http_endpoints_trustee_upload_audit_and_malformed_ballot_rejection(self):
    for curve in CURVES:
      with self.subTest(curve=curve):
        datatype = DATATYPES[curve]
        election = models.Election.objects.create(
          admin=self.user,
          uuid=str(uuid.uuid4()),
          datatype=datatype,
          short_name='http-%s' % curve.lower(),
          name='HTTP EC %s' % curve,
          description='desc',
          questions=sample_questions(),
          openreg=True,
        )
        election.generate_trustee()

        # External trustee uploads key via HTTP endpoint
        ext_trustee = models.Trustee.objects.create(
          election=election,
          uuid=str(uuid.uuid4()),
          name='External HTTP',
          email='ext-http@example.com',
        )
        kp = ec.ECCryptosystem(curve).generate_keypair()
        pok = kp.sk.prove_sk(election.uuid, ext_trustee.uuid)

        # Log in as the external trustee via the real trustee login endpoint
        login_resp = self.client.get(
          '/helios/t/%s/%s/%s' % (election.short_name, ext_trustee.email, ext_trustee.secret)
        )
        self.assertEqual(login_resp.status_code, 302)
        session = self.client.session
        session['csrf_token'] = 'csrf-tok'
        session.save()

        # Key generator & check-sk pages render with curve
        kg_resp = self.client.get('/helios/elections/%s/trustees/%s/keygenerator' % (election.uuid, ext_trustee.uuid))
        self.assertEqual(kg_resp.status_code, 200)
        self.assertContains(kg_resp, '"%s"' % curve)

        # M5: Malformed or wrong-scheme trustee key upload returns 400 cleanly, not 500
        bad_pk_resp = self.client.post(
          '/helios/elections/%s/trustees/%s/upoad-pk' % (election.uuid, ext_trustee.uuid),
          {'public_key_json': '{"public_key": {"p": "1", "q": "1", "g": "1", "y": "1"}, "pok": {}}', 'csrf_token': 'csrf-tok'},
        )
        self.assertEqual(bad_pk_resp.status_code, 400)
        garbage_pk_resp = self.client.post(
          '/helios/elections/%s/trustees/%s/upoad-pk' % (election.uuid, ext_trustee.uuid),
          {'public_key_json': 'not-json', 'csrf_token': 'csrf-tok'},
        )
        self.assertEqual(garbage_pk_resp.status_code, 400)

        upload_payload = utils.to_json({'public_key': kp.pk.to_dict(), 'pok': pok.to_dict()})
        resp = self.client.post(
          '/helios/elections/%s/trustees/%s/upoad-pk' % (election.uuid, ext_trustee.uuid),
          {'public_key_json': upload_payload, 'csrf_token': 'csrf-tok'},
        )
        self.assertEqual(resp.status_code, 302)
        ext_trustee.refresh_from_db()
        self.assertEqual(ext_trustee.public_key, kp.pk)

        election.freeze()

        # Check audited ballot endpoint hashes without randomness matching compact Smart Ballot Tracker (L3)
        ev = homomorphic.EncryptedVote.fromElectionAndAnswers(election, [[1], [0]])
        audit_json = ev.ld_object.includeRandomness().serialize()
        audit_resp = self.client.post(
          '/helios/elections/%s/post-audited-ballot' % election.uuid,
          {'audited_ballot': audit_json},
        )
        self.assertEqual(audit_resp.status_code, 200)
        ab = models.AuditedBallot.objects.get(election=election)
        expected_tracker = crypto_utils.hash_b64(
          json.dumps(ev.ld_object.toDict(complete=True), sort_keys=True, separators=(',', ':'))
        )
        self.assertEqual(ab.vote_hash, expected_tracker)

        # Malformed or wrong-shape audited ballots return 400 cleanly before decoding
        bad_audit = self.client.post(
          '/helios/elections/%s/post-audited-ballot' % election.uuid,
          {'audited_ballot': '{"answers": [{"choices": [{"alpha": "BAD", "beta": "BAD"}]}]}'},
        )
        self.assertEqual(bad_audit.status_code, 400)

        oversized_shape = {
          'answers': [
            {
              'choices': [{'alpha': 'AA', 'beta': 'AA'}] * 100,
              'individual_proofs': [[]] * 100,
              'overall_proof': None,
            },
            {
              'choices': [{'alpha': 'AA', 'beta': 'AA'}] * 2,
              'individual_proofs': [[]] * 2,
              'overall_proof': None,
            },
          ],
          'election_hash': election.compute_hash(),
          'election_uuid': election.uuid,
        }
        bad_shape_audit = self.client.post(
          '/helios/elections/%s/post-audited-ballot' % election.uuid,
          {'audited_ballot': json.dumps(oversized_shape)},
        )
        self.assertEqual(bad_shape_audit.status_code, 400)

        # Malformed ballot at cast_confirm returns 400 cleanly, not 500
        voter = models.Voter.objects.create(
          election=election,
          uuid=str(uuid.uuid4()),
          user=self.user,
          voter_login_id=self.user.user_id,
          voter_name=self.user.name,
        )
        session = self.client.session
        session['user'] = {'type': self.user.user_type, 'user_id': self.user.user_id}
        session['encrypted_vote'] = '{"answers": [{"choices": [{"alpha": "NOT_A_POINT", "beta": "AA"}], "individual_proofs": [], "overall_proof": null}], "election_hash": "x", "election_uuid": "y"}'
        session['csrf_token'] = 'csrf-tok'
        session.save()

        bad_cast = self.client.get('/helios/elections/%s/cast_confirm' % election.uuid)
        self.assertEqual(bad_cast.status_code, 400)

        # Valid ballot cast + tally + HTTP external trustee decryption upload
        cv = models.CastVote.objects.create(voter=voter, vote=ev, vote_hash=crypto_utils.hash_b64(ev.toJSON()))
        self.assertTrue(cv.verify_and_store())
        election.compute_tally()
        election.helios_trustee_decrypt()

        # Log in as the external trustee via the real trustee login endpoint
        login_resp = self.client.get(
          '/helios/t/%s/%s/%s' % (election.short_name, ext_trustee.email, ext_trustee.secret)
        )
        self.assertEqual(login_resp.status_code, 302)
        session = self.client.session
        session['csrf_token'] = 'csrf-tok'
        session.save()

        dec_page = self.client.get('/helios/elections/%s/trustees/%s/decrypt-and-prove' % (election.uuid, ext_trustee.uuid))
        self.assertEqual(dec_page.status_code, 200)
        self.assertContains(dec_page, election.compute_hash())

        tally = election.encrypted_tally
        tally.init_election(election)
        factors, proofs = tally.decryption_factors_and_proofs(kp.sk, election_hash=election.compute_hash())
        dec_payload = utils.to_json({
          'decryption_factors': [[pt.encode() for pt in q] for q in factors],
          'decryption_proofs': [[p.to_dict() for p in q] for q in proofs],
        })

        # Malformed decryption upload returns FAILURE cleanly
        bad_dec = self.client.post(
          '/helios/elections/%s/trustees/%s/upload-decryption' % (election.uuid, ext_trustee.uuid),
          {'factors_and_proofs': '{"decryption_factors": [["INVALID"]], "decryption_proofs": []}', 'csrf_token': 'csrf-tok'},
        )
        self.assertEqual(bad_dec.content, b'FAILURE')

        # Valid decryption upload returns SUCCESS
        ok_dec = self.client.post(
          '/helios/elections/%s/trustees/%s/upload-decryption' % (election.uuid, ext_trustee.uuid),
          {'factors_and_proofs': dec_payload, 'csrf_token': 'csrf-tok'},
        )
        self.assertEqual(ok_dec.content, b'SUCCESS')

        election.combine_decryptions()
        self.assertEqual(election.result, [[0, 1, 0], [1, 0]])


class ECElectionBlackboxTests(TestCase):
  """M1: End-to-end blackbox HTTP election flow on both P-384 and P-521."""

  fixtures = ['users.json']

  def test_full_blackbox_election_p384_and_p521(self):
    from helios.tests import ElectionBlackboxTests
    user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
    for curve, dt in (('P-384', '2026/p384/Election'), ('P-521', '2026/p521/Election')):
      with self.subTest(curve=curve), override_settings(HELIOS_DEFAULT_ELECTION_DATATYPE=dt):
        session = self.client.session
        session['user'] = {'type': user.user_type, 'user_id': user.user_id}
        session['csrf_token'] = 'bb-csrf'
        session.save()

        sname = 'bb-%s' % curve.lower()
        resp = self.client.post('/helios/elections/new', {
          'short_name': sname,
          'name': 'Blackbox %s' % curve,
          'description': 'Desc',
          'election_type': 'election',
          'use_voter_aliases': '0',
          'use_advanced_audit_features': '1',
          'private_p': 'False',
          'csrf_token': 'bb-csrf',
        })
        self.assertEqual(resp.status_code, 302)
        el = models.Election.objects.get(short_name=sname)
        self.assertEqual(el.datatype, dt)
        self.assertEqual(el.curve, curve)

        # Save questions, open registration, freeze via HTTP
        self.assertEqual(
          self.client.post('/helios/elections/%s/save_questions' % el.uuid, {
            'questions_json': utils.to_json(sample_questions()),
            'csrf_token': 'bb-csrf',
          }).content,
          b'SUCCESS',
        )
        self.client.post('/helios/elections/%s/voters/eligibility' % el.uuid, {
          'eligibility': 'openreg',
          'csrf_token': 'bb-csrf',
        })
        self.assertEqual(
          self.client.post('/helios/elections/%s/freeze' % el.uuid, {'csrf_token': 'bb-csrf'}).status_code,
          302,
        )

        # Public election JSON exposes curve and public_key
        el_json_resp = self.client.get('/helios/elections/%s' % el.uuid)
        self.assertEqual(el_json_resp.status_code, 200)
        el_data = el_json_resp.json()
        self.assertEqual(el_data['curve'], curve)
        self.assertEqual(el_data['public_key']['curve'], curve)

        # Cast a ballot through /cast -> /cast_confirm -> background verify task
        el.refresh_from_db()
        ev = homomorphic.EncryptedVote.fromElectionAndAnswers(el, [[1], [0]])
        ev_json = json.dumps(ev.ld_object.toDict(), sort_keys=True, separators=(',', ':'))
        cast_resp = self.client.post('/helios/elections/%s/cast' % el.uuid, {'encrypted_vote': ev_json})
        self.assertEqual(cast_resp.status_code, 302)
        confirm_get = self.client.get('/helios/elections/%s/cast_confirm' % el.uuid)
        self.assertEqual(confirm_get.status_code, 200)
        confirm_post = self.client.post('/helios/elections/%s/cast_confirm' % el.uuid, {'csrf_token': 'bb-csrf'})
        self.assertEqual(confirm_post.status_code, 302)
        run_queued_tasks()

        # Compute tally + Helios decrypt via HTTP + background tasks
        tally_resp = self.client.post('/helios/elections/%s/compute_tally' % el.uuid, {'csrf_token': 'bb-csrf'})
        self.assertEqual(tally_resp.status_code, 302)
        run_queued_tasks()

        # Combine decryptions & release result via HTTP
        combine_resp = self.client.post('/helios/elections/%s/combine_decryptions' % el.uuid, {'csrf_token': 'bb-csrf'})
        self.assertEqual(combine_resp.status_code, 302)
        release_resp = self.client.post('/helios/elections/%s/release_result' % el.uuid, {'csrf_token': 'bb-csrf'})
        self.assertEqual(release_resp.status_code, 302)

        # Public result & trustee endpoints return verified curve data
        res_resp = self.client.get('/helios/elections/%s/result' % el.uuid)
        self.assertEqual(res_resp.json(), [[0, 1, 0], [1, 0]])
        tr_resp = self.client.get('/helios/elections/%s/trustees/' % el.uuid)
        self.assertEqual(tr_resp.json()[0]['public_key']['curve'], curve)
        self.assertEqual(tr_resp.json()[0]['pok']['commitment'], '')

  def test_non_canonical_ec_ballot_submissions_rejected(self):
    """EC /cast_confirm rejects non-canonical ballot encodings instead of silently re-hashing."""
    user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')

    def _login():
      session = self.client.session
      session['user'] = {'type': user.user_type, 'user_id': user.user_id}
      session['csrf_token'] = 'bb-csrf'
      session.save()

    with override_settings(HELIOS_DEFAULT_ELECTION_DATATYPE='2026/p384/Election'):
      _login()
      resp = self.client.post('/helios/elections/new', {
        'short_name': 'ec-canonical-check',
        'name': 'Canonical Check',
        'description': 'Desc',
        'election_type': 'election',
        'use_voter_aliases': '0',
        'use_advanced_audit_features': '1',
        'private_p': 'False',
        'csrf_token': 'bb-csrf',
      })
      self.assertEqual(resp.status_code, 302)
      el = models.Election.objects.get(short_name='ec-canonical-check')
      self.client.post('/helios/elections/%s/save_questions' % el.uuid, {
        'questions_json': utils.to_json(sample_questions()),
        'csrf_token': 'bb-csrf',
      })
      self.client.post('/helios/elections/%s/voters/eligibility' % el.uuid, {
        'eligibility': 'openreg',
        'csrf_token': 'bb-csrf',
      })
      self.client.post('/helios/elections/%s/freeze' % el.uuid, {'csrf_token': 'bb-csrf'})
      el.refresh_from_db()

      ev = homomorphic.EncryptedVote.fromElectionAndAnswers(el, [[1], [0]])
      ev_dict = ev.ld_object.toDict(complete=True)
      canonical = json.dumps(ev_dict, sort_keys=True, separators=(',', ':'))

      # Construct non-canonical variants of the same valid EC ballot
      spaced = json.dumps(ev_dict, sort_keys=True)  # Python default ", " and ": "
      unsorted = json.dumps(
        {'election_uuid': ev_dict['election_uuid'], 'answers': ev_dict['answers'], 'election_hash': ev_dict['election_hash']},
        separators=(',', ':'),
      )
      extra_key_dict = dict(ev_dict, extra='ignored')
      extra_key = json.dumps(extra_key_dict, sort_keys=True, separators=(',', ':'))
      trailing_newline = canonical + '\n'
      duplicate_key = canonical[:-1] + ',"election_uuid":' + json.dumps(ev_dict['election_uuid']) + '}'

      for label, bad_payload in [
        ('spaced', spaced),
        ('unsorted', unsorted),
        ('extra_key', extra_key),
        ('trailing_newline', trailing_newline),
        ('duplicate_key', duplicate_key),
      ]:
        with self.subTest(variant=label):
          _login()
          cast_resp = self.client.post('/helios/elections/%s/cast' % el.uuid, {'encrypted_vote': bad_payload})
          self.assertEqual(cast_resp.status_code, 302)
          confirm_get = self.client.get('/helios/elections/%s/cast_confirm' % el.uuid)
          self.assertEqual(confirm_get.status_code, 400)
          self.assertNotIn('encrypted_vote', self.client.session)
          self.assertEqual(models.CastVote.objects.filter(voter__election=el).count(), 0)

      # Canonical form succeeds and stores the exact raw-byte tracker
      _login()
      cast_resp = self.client.post('/helios/elections/%s/cast' % el.uuid, {'encrypted_vote': canonical})
      self.assertEqual(cast_resp.status_code, 302)
      confirm_get = self.client.get('/helios/elections/%s/cast_confirm' % el.uuid)
      self.assertEqual(confirm_get.status_code, 200)
      confirm_post = self.client.post('/helios/elections/%s/cast_confirm' % el.uuid, {'csrf_token': 'bb-csrf'})
      self.assertEqual(confirm_post.status_code, 302)
      cv = models.CastVote.objects.get(voter__election=el)
      self.assertEqual(cv.vote_hash, crypto_utils.hash_b64(canonical))

  def test_deferred_election_datatype_immutability_and_no_extra_query(self):
    """Immutability guard still rejects datatype changes on .defer('datatype') / .only('id'),
    while saving an untouched deferred election does not lazily load datatype."""
    user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
    el = models.Election.objects.create(
      uuid=str(uuid.uuid4()),
      short_name='ec-defer-immut',
      name='Deferred Immutability',
      description='Desc',
      admin=user,
      datatype='2026/p384/Election',
    )

    for qs in (
      models.Election.objects.defer('datatype'),
      models.Election.objects.only('id'),
    ):
      loaded = qs.get(pk=el.pk)
      loaded.datatype = 'legacy/Election'
      with self.assertRaises(ValueError):
        loaded.save()
      el.refresh_from_db()
      self.assertEqual(el.datatype, '2026/p384/Election')

    # Saving an untouched deferred instance must not issue an extra SELECT for datatype
    deferred = models.Election.objects.only('id', 'name').get(pk=el.pk)
    deferred.name = 'Updated Name'
    with self.assertNumQueries(1):
      deferred.save(update_fields=['name'])
    self.assertNotIn('datatype', deferred.__dict__)

