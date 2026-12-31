"""
Factory for generating distinct Helios elliptic-curve datatype families.

Because helios.datatypes resolves nested types by absolute string name and stamps
`.datatype` directly onto the returned class object, each curve family needs its
own freshly generated class hierarchy.
"""

from helios import models
from helios.crypto import ec as crypto_ec
from helios.datatypes import LDObject, ListObject, arrayOf
from helios.workflows import homomorphic


def build_ec_family(prefix, curve_name):
  """
  Build a complete, self-contained elliptic-curve ElGamal datatype family for
  `curve_name` ('P-384' or 'P-521') under `prefix` (e.g. '2026/p384').
  """
  crypto_ec.get_curve(curve_name)

  def t(name):
    return "%s/%s" % (prefix, name)

  class FamilyObject(LDObject):
    WRAPPED_OBJ_CLASS = dict
    USE_JSON_LD = False

  class ECPoint(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = object

    def loadData(self):
      pass

    def loadDataFromDict(self, d):
      self.wrapped_obj = crypto_ec.ECPoint.decode(curve_name, d)

    def toDict(self, complete=False):
      if not isinstance(self.wrapped_obj, crypto_ec.ECPoint) or self.wrapped_obj.curve != curve_name:
        raise ValueError("Expected ECPoint on %s" % curve_name)
      return self.wrapped_obj.encode()

  class ECScalar(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = int

    def loadData(self):
      pass

    def loadDataFromDict(self, d):
      self.wrapped_obj = crypto_ec.decode_scalar(curve_name, d)

    def toDict(self, complete=False):
      return crypto_ec.encode_scalar(curve_name, self.wrapped_obj)

  class Election(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = models.Election
    FIELDS = [
      'uuid', 'questions', 'name', 'short_name', 'description', 'voters_hash',
      'openreg', 'frozen_at', 'public_key', 'cast_url', 'use_voter_aliases',
      'voting_starts_at', 'voting_ends_at', 'curve',
    ]
    STRUCTURED_FIELDS = {
      'public_key': t('EGPublicKey'),
      'voting_starts_at': 'core/Timestamp',
      'voting_ends_at': 'core/Timestamp',
      'frozen_at': 'core/Timestamp',
    }
    STORED_FIELDS = {
      'private_key': t('EGSecretKey'),
      'encrypted_tally': t('Tally'),
    }

  class EncryptedAnswer(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = homomorphic.EncryptedAnswer
    FIELDS = ['choices', 'individual_proofs', 'overall_proof']
    STRUCTURED_FIELDS = {
      'choices': arrayOf(t('EGCiphertext')),
      'individual_proofs': arrayOf(t('EGZKDisjunctiveProof')),
      'overall_proof': t('EGZKDisjunctiveProof'),
    }

    def loadDataFromDict(self, d):
      if not isinstance(d, dict):
        raise ValueError("EncryptedAnswer must be a dict")
      if not isinstance(d.get('choices'), list) or not isinstance(d.get('individual_proofs'), list):
        raise ValueError("EncryptedAnswer choices and individual_proofs must be lists")
      if any(el is None for el in d['choices']) or any(el is None for el in d['individual_proofs']):
        raise ValueError("EncryptedAnswer cannot contain null choices or proofs")
      if 'overall_proof' not in d:
        raise ValueError("EncryptedAnswer missing overall_proof")
      super(EncryptedAnswer, self).loadDataFromDict(d)

  class EncryptedAnswerWithRandomness(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = homomorphic.EncryptedAnswer
    FIELDS = ['choices', 'individual_proofs', 'overall_proof', 'randomness', 'answer']
    STRUCTURED_FIELDS = {
      'choices': arrayOf(t('EGCiphertext')),
      'individual_proofs': arrayOf(t('EGZKDisjunctiveProof')),
      'overall_proof': t('EGZKDisjunctiveProof'),
      'randomness': arrayOf(t('ECScalar')),
    }

    def loadDataFromDict(self, d):
      if not isinstance(d, dict):
        raise ValueError("EncryptedAnswerWithRandomness must be a dict")
      if not isinstance(d.get('choices'), list) or not isinstance(d.get('individual_proofs'), list):
        raise ValueError("EncryptedAnswer choices and individual_proofs must be lists")
      if not isinstance(d.get('randomness'), list):
        raise ValueError("EncryptedAnswer randomness must be a list")
      if any(el is None for el in d['choices']) or any(el is None for el in d['individual_proofs']) or any(el is None for el in d['randomness']):
        raise ValueError("EncryptedAnswer cannot contain null elements")
      if 'overall_proof' not in d:
        raise ValueError("EncryptedAnswer missing overall_proof")
      super(EncryptedAnswerWithRandomness, self).loadDataFromDict(d)

  class EncryptedVote(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = homomorphic.EncryptedVote
    FIELDS = ['answers', 'election_hash', 'election_uuid']
    STRUCTURED_FIELDS = {
      'answers': arrayOf(t('EncryptedAnswer')),
    }

    def loadDataFromDict(self, d):
      if not isinstance(d, dict) or not isinstance(d.get('answers'), list):
        raise ValueError("EncryptedVote must be a dict with answers list")
      if any(el is None for el in d['answers']):
        raise ValueError("EncryptedVote answers cannot contain null")
      if not isinstance(d.get('election_hash'), str) or not isinstance(d.get('election_uuid'), str):
        raise ValueError("EncryptedVote election_hash and election_uuid must be strings")
      super(EncryptedVote, self).loadDataFromDict(d)
      self.wrapped_obj.datatype = t('EncryptedVote')

    def includeRandomness(self):
      return self.instantiate(self.wrapped_obj, datatype=t('EncryptedVoteWithRandomness'))

  class EncryptedVoteWithRandomness(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = homomorphic.EncryptedVote
    FIELDS = ['answers', 'election_hash', 'election_uuid']
    STRUCTURED_FIELDS = {
      'answers': arrayOf(t('EncryptedAnswerWithRandomness')),
    }

    def loadDataFromDict(self, d):
      if not isinstance(d, dict) or not isinstance(d.get('answers'), list):
        raise ValueError("EncryptedVoteWithRandomness must be a dict with answers list")
      if any(el is None for el in d['answers']):
        raise ValueError("EncryptedVote answers cannot contain null")
      if not isinstance(d.get('election_hash'), str) or not isinstance(d.get('election_uuid'), str):
        raise ValueError("EncryptedVote election_hash and election_uuid must be strings")
      super(EncryptedVoteWithRandomness, self).loadDataFromDict(d)
      self.wrapped_obj.datatype = t('EncryptedVote')

  class Voter(FamilyObject):
    CURVE_NAME = curve_name
    FIELDS = ['election_uuid', 'uuid', 'voter_type', 'voter_id_hash', 'name']
    ALIASED_VOTER_FIELDS = ['election_uuid', 'uuid', 'alias']
    STORED_FIELDS = {
      'vote': t('EncryptedVote'),
    }

    def toDict(self, complete=False):
      if self.wrapped_obj.alias is not None:
        return super(Voter, self).toDict(self.ALIASED_VOTER_FIELDS, complete=complete)
      else:
        return super(Voter, self).toDict(complete=complete)

  class ShortCastVote(FamilyObject):
    CURVE_NAME = curve_name
    FIELDS = ['cast_at', 'voter_uuid', 'voter_hash', 'vote_hash']
    STRUCTURED_FIELDS = {'cast_at': 'core/Timestamp'}

  class CastVote(FamilyObject):
    CURVE_NAME = curve_name
    FIELDS = ['vote', 'cast_at', 'voter_uuid', 'voter_hash', 'vote_hash']
    STRUCTURED_FIELDS = {
      'cast_at': 'core/Timestamp',
      'vote': t('EncryptedVote'),
    }

    @property
    def short(self):
      return self.instantiate(self.wrapped_obj, datatype=t('ShortCastVote'))

  class Trustee(FamilyObject):
    CURVE_NAME = curve_name
    FIELDS = ['uuid', 'public_key', 'public_key_hash', 'pok', 'decryption_factors', 'decryption_proofs', 'email']
    STRUCTURED_FIELDS = {
      'public_key': t('EGPublicKey'),
      'pok': t('DLogProof'),
      'decryption_factors': arrayOf(arrayOf(t('ECPoint'))),
      'decryption_proofs': arrayOf(arrayOf(t('EGZKProof'))),
    }
    STORED_FIELDS = {
      'secret_key': t('EGSecretKey'),
    }

  class EGPublicKey(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = crypto_ec.ECPublicKey
    FIELDS = ['curve', 'y']

    def loadData(self):
      pass

    def loadDataFromDict(self, d):
      self.wrapped_obj = crypto_ec.ECPublicKey.from_dict(d, expected_curve=curve_name)

    def toDict(self, complete=False):
      if not isinstance(self.wrapped_obj, crypto_ec.ECPublicKey) or self.wrapped_obj.curve != curve_name:
        raise ValueError("Expected ECPublicKey on %s" % curve_name)
      self.wrapped_obj.validate()
      return self.wrapped_obj.to_dict()

  class EGSecretKey(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = crypto_ec.ECSecretKey
    FIELDS = ['public_key', 'x']

    def loadData(self):
      pass

    def loadDataFromDict(self, d):
      self.wrapped_obj = crypto_ec.ECSecretKey.from_dict(d, expected_curve=curve_name)

    def toDict(self, complete=False):
      if not isinstance(self.wrapped_obj, crypto_ec.ECSecretKey) or self.wrapped_obj.curve != curve_name:
        raise ValueError("Expected ECSecretKey on %s" % curve_name)
      return self.wrapped_obj.to_dict()

  class EGCiphertext(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = crypto_ec.ECCiphertext
    FIELDS = ['alpha', 'beta']

    def loadData(self):
      pass

    def loadDataFromDict(self, d):
      self.wrapped_obj = crypto_ec.ECCiphertext.from_dict(d, curve=curve_name)

    def toDict(self, complete=False):
      if not isinstance(self.wrapped_obj, crypto_ec.ECCiphertext) or self.wrapped_obj.curve != curve_name:
        raise ValueError("Expected ECCiphertext on %s" % curve_name)
      return self.wrapped_obj.to_dict()

  class EGZKProof(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = crypto_ec.ECZKProof
    FIELDS = ['challenge', 'commitment', 'response']

    def loadData(self):
      pass

    def loadDataFromDict(self, d):
      self.wrapped_obj = crypto_ec.ECZKProof.from_dict(d, curve=curve_name)

    def toDict(self, complete=False):
      if not isinstance(self.wrapped_obj, crypto_ec.ECZKProof) or self.wrapped_obj.curve != curve_name:
        raise ValueError("Expected ECZKProof on %s" % curve_name)
      return self.wrapped_obj.to_dict()

  class EGZKDisjunctiveProof(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = crypto_ec.ECZKDisjunctiveProof
    FIELDS = ['proofs']

    def loadData(self):
      pass

    def loadDataFromDict(self, d):
      self.wrapped_obj = crypto_ec.ECZKDisjunctiveProof.from_dict(d, curve=curve_name)

    def toDict(self, complete=False):
      if not isinstance(self.wrapped_obj, crypto_ec.ECZKDisjunctiveProof) or self.wrapped_obj.curve != curve_name:
        raise ValueError("Expected ECZKDisjunctiveProof on %s" % curve_name)
      return self.wrapped_obj.to_dict()

  class DLogProof(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = crypto_ec.ECDLogProof
    FIELDS = ['challenge', 'commitment', 'response']

    def loadData(self):
      pass

    def loadDataFromDict(self, d):
      self.wrapped_obj = crypto_ec.ECDLogProof.from_dict(d, curve=curve_name)

    def toDict(self, complete=False):
      if not isinstance(self.wrapped_obj, crypto_ec.ECDLogProof) or self.wrapped_obj.curve != curve_name:
        raise ValueError("Expected ECDLogProof on %s" % curve_name)
      return self.wrapped_obj.to_dict()

  class Result(FamilyObject):
    WRAPPED_OBJ = list

    def loadDataFromDict(self, d):
      self.wrapped_obj = d

    def toDict(self, complete=False):
      return self.wrapped_obj

  class Questions(ListObject, FamilyObject):
    WRAPPED_OBJ = list

  class Tally(FamilyObject):
    CURVE_NAME = curve_name
    WRAPPED_OBJ_CLASS = homomorphic.Tally
    FIELDS = ['tally', 'num_tallied']
    STRUCTURED_FIELDS = {
      'tally': arrayOf(arrayOf(t('EGCiphertext'))),
    }

    def loadDataFromDict(self, d):
      super(Tally, self).loadDataFromDict(d)
      self.wrapped_obj.datatype = t('Tally')

  class Eligibility(ListObject, FamilyObject):
    WRAPPED_OBJ = list

  return {
    'ECPoint': ECPoint,
    'ECScalar': ECScalar,
    'Election': Election,
    'EncryptedAnswer': EncryptedAnswer,
    'EncryptedAnswerWithRandomness': EncryptedAnswerWithRandomness,
    'EncryptedVote': EncryptedVote,
    'EncryptedVoteWithRandomness': EncryptedVoteWithRandomness,
    'Voter': Voter,
    'ShortCastVote': ShortCastVote,
    'CastVote': CastVote,
    'Trustee': Trustee,
    'EGPublicKey': EGPublicKey,
    'EGSecretKey': EGSecretKey,
    'EGCiphertext': EGCiphertext,
    'EGZKProof': EGZKProof,
    'EGZKDisjunctiveProof': EGZKDisjunctiveProof,
    'DLogProof': DLogProof,
    'Result': Result,
    'Questions': Questions,
    'Tally': Tally,
    'Eligibility': Eligibility,
  }
