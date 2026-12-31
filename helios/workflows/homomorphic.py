"""
homomorphic workflow and algorithms for Helios

Ben Adida
2008-08-30
reworked 2011-01-09
"""

import logging
from helios.crypto import algs, ec as crypto_ec
from . import WorkflowObject


def _is_ec_obj(obj):
  return getattr(obj, 'is_ec', False)


def _election_hash_fresh(election):
  if hasattr(election, 'compute_hash'):
    h = election.compute_hash()
  else:
    h = election.hash
  return h if isinstance(h, str) else h.decode()

class EncryptedAnswer(WorkflowObject):
  """
  An encrypted answer to a single election question
  """

  def __init__(self, choices=None, individual_proofs=None, overall_proof=None, randomness=None, answer=None):
    self.choices = choices
    self.individual_proofs = individual_proofs
    self.overall_proof = overall_proof
    self.randomness = randomness
    self.answer = answer
    
  @classmethod
  def generate_plaintexts(cls, pk, min=0, max=1):
    if _is_ec_obj(pk):
      return [crypto_ec.ECPlaintext(i, pk) for i in range(min, max + 1)]

    plaintexts = []
    running_product = 1
    
    # run the product up to the min
    for i in range(max+1):
      # if we're in the range, add it to the array
      if i >= min:
        plaintexts.append(algs.EGPlaintext(running_product, pk))
        
      # next value in running product
      running_product = (running_product * pk.g) % pk.p
      
    return plaintexts

  def verify_plaintexts_and_randomness(self, pk):
    """
    this applies only if the explicit answers and randomness factors are given
    we do not verify the proofs here, that is the verify() method
    """
    if not hasattr(self, 'answer'):
      return False
    
    for choice_num in range(len(self.choices)):
      choice = self.choices[choice_num]
      choice.pk = pk
      
      # redo the encryption
      # WORK HERE (paste from below encryption)
    
    return False
    
  def matches_question(self, question):
    """
    one choice and one proof per answer, and an overall proof exactly when the question has a max
    """
    if self.choices is None or self.individual_proofs is None:
      return False

    num_answers = len(question['answers'])
    if not (len(self.choices) == len(self.individual_proofs) == num_answers):
      return False

    return (self.overall_proof is None) == (question['max'] is None)

  def verify(self, pk, min=0, max=1, election_hash=None, question_num=None):
    possible_plaintexts = self.generate_plaintexts(pk)
    if _is_ec_obj(pk):
      homomorphic_sum = pk.identity_ciphertext()

      for choice_num in range(len(self.choices)):
        choice = self.choices[choice_num]
        choice.pk = pk
        individual_proof = self.individual_proofs[choice_num]

        if not choice.check_group_membership(pk):
          return False

        if not choice.verify_choice_proof(
          possible_plaintexts, individual_proof, election_hash, question_num, choice_num
        ):
          return False

        if max is not None:
          homomorphic_sum = choice * homomorphic_sum

      if max is not None:
        sum_possible_plaintexts = self.generate_plaintexts(pk, min=min, max=max)
        return homomorphic_sum.verify_overall_proof(
          sum_possible_plaintexts, self.overall_proof, election_hash, question_num
        )
      else:
        return self.overall_proof is None

    homomorphic_sum = 0
      
    for choice_num in range(len(self.choices)):
      choice = self.choices[choice_num]
      choice.pk = pk
      individual_proof = self.individual_proofs[choice_num]

      # verify that elements belong to the proper group
      if not choice.check_group_membership(pk):
        return False

      # verify the proof on the encryption of that choice
      if not choice.verify_disjunctive_encryption_proof(possible_plaintexts, individual_proof, algs.EG_disjunctive_challenge_generator):
        return False

      # compute homomorphic sum if needed
      if max is not None:
        homomorphic_sum = choice * homomorphic_sum
    
    if max is not None:
      # determine possible plaintexts for the sum
      sum_possible_plaintexts = self.generate_plaintexts(pk, min=min, max=max)

      # verify the sum
      return homomorphic_sum.verify_disjunctive_encryption_proof(sum_possible_plaintexts, self.overall_proof, algs.EG_disjunctive_challenge_generator)
    else:
      # approval voting, no need for overall proof verification
      return True
        
  @classmethod
  def fromElectionAndAnswer(cls, election, question_num, answer_indexes):
    """
    Given an election, a question number, and a list of answers to that question
    in the form of an array of 0-based indexes into the answer array,
    produce an EncryptedAnswer that works.
    """
    question = election.questions[question_num]
    answers = question['answers']
    pk = election.public_key
    
    # initialize choices, individual proofs, randomness and overall proof
    choices = [None for a in range(len(answers))]
    individual_proofs = [None for a in range(len(answers))]
    overall_proof = None
    randomness = [None for a in range(len(answers))]
    
    # possible plaintexts [0, 1]
    plaintexts = cls.generate_plaintexts(pk)
    
    # keep track of number of options selected.
    num_selected_answers = 0;
    
    # homomorphic sum of all
    is_ec = _is_ec_obj(pk)
    election_hash = _election_hash_fresh(election) if is_ec else None
    homomorphic_sum = pk.identity_ciphertext() if is_ec else 0
    randomness_sum = 0

    # min and max for number of answers, useful later
    min_answers = 0
    if 'min' in question:
      min_answers = question['min']
    max_answers = question['max']

    # go through each possible answer and encrypt either a g^0 or a g^1.
    for answer_num in range(len(answers)):
      plaintext_index = 0
      
      # assuming a list of answers
      if answer_num in answer_indexes:
        plaintext_index = 1
        num_selected_answers += 1

      # randomness and encryption
      if is_ec:
        randomness[answer_num] = crypto_ec.random_nonzero_scalar(pk.curve)
        choices[answer_num] = pk.encrypt_with_r(plaintexts[plaintext_index], randomness[answer_num])
        individual_proofs[answer_num] = choices[answer_num].generate_choice_proof(
          plaintexts, plaintext_index, randomness[answer_num], election_hash, question_num, answer_num
        )
      else:
        randomness[answer_num] = algs.random.mpz_lt(pk.q)
        choices[answer_num] = pk.encrypt_with_r(plaintexts[plaintext_index], randomness[answer_num])
        individual_proofs[answer_num] = choices[answer_num].generate_disjunctive_encryption_proof(plaintexts, plaintext_index, 
                                                  randomness[answer_num], algs.EG_disjunctive_challenge_generator)
                                                
      # sum things up homomorphically if needed
      if max_answers is not None:
        homomorphic_sum = choices[answer_num] * homomorphic_sum
        randomness_sum = (randomness_sum + randomness[answer_num]) % pk.q

    # prove that the sum is 0 or 1 (can be "blank vote" for this answer)
    # num_selected_answers is 0 or 1, which is the index into the plaintext that is actually encoded
    
    if num_selected_answers < min_answers:
      raise Exception("Need to select at least %s answer(s)" % min_answers)
    
    if max_answers is not None:
      sum_plaintexts = cls.generate_plaintexts(pk, min=min_answers, max=max_answers)
    
      # need to subtract the min from the offset
      if is_ec:
        overall_proof = homomorphic_sum.generate_overall_proof(
          sum_plaintexts, num_selected_answers - min_answers, randomness_sum,
          election_hash, question_num
        )
      else:
        overall_proof = homomorphic_sum.generate_disjunctive_encryption_proof(sum_plaintexts, num_selected_answers - min_answers, randomness_sum, algs.EG_disjunctive_challenge_generator);
    else:
      # approval voting
      overall_proof = None
    
    return cls(choices, individual_proofs, overall_proof, randomness, answer_indexes)
    
# WORK HERE

class EncryptedVote(WorkflowObject):
  """
  An encrypted ballot
  """
  def __init__(self, datatype=None):
    self.encrypted_answers = []
    self._datatype = datatype or "legacy/EncryptedVote"

  @property
  def datatype(self):
    return self._datatype

  @datatype.setter
  def datatype(self, value):
    self._datatype = value

  def _answers_get(self):
    return self.encrypted_answers

  def _answers_set(self, value):
    self.encrypted_answers = value

  answers = property(_answers_get, _answers_set)

  def matches_questions(self, questions):
    if self.encrypted_answers is None or questions is None:
      return False

    if len(self.encrypted_answers) != len(questions):
      return False

    return all(ea.matches_question(q) for ea, q in zip(self.encrypted_answers, questions))

  def verify(self, election):
    if not self.matches_questions(election.questions):
      logging.error("Encrypted answers do not match the election questions")
      return False

    # check scheme / datatype match
    expected_vote_datatype = getattr(election, 'datatype', 'legacy/Election').replace('Election', 'EncryptedVote')
    if self.datatype != expected_vote_datatype:
      logging.error("Incorrect vote datatype %s vs %s" % (self.datatype, expected_vote_datatype))
      return False

    # check hash
    if not isinstance(self.election_hash, (str, bytes)):
      logging.error("Malformed election_hash type: %r" % (type(self.election_hash).__name__,))
      return False
    our_election_hash = self.election_hash if isinstance(self.election_hash, str) else self.election_hash.decode()
    actual_election_hash = _election_hash_fresh(election)
    if our_election_hash != actual_election_hash:
      logging.error(f"Incorrect election_hash {our_election_hash} vs {actual_election_hash} ")
      return False

    # check ID
    if not isinstance(self.election_uuid, (str, bytes)):
      logging.error("Malformed election_uuid type: %r" % (type(self.election_uuid).__name__,))
      return False
    our_election_uuid = self.election_uuid if isinstance(self.election_uuid, str) else self.election_uuid.decode()
    actual_election_uuid = election.uuid if isinstance(election.uuid, str) else election.uuid.decode()
    if our_election_uuid != actual_election_uuid:
      logging.error(f"Incorrect election_uuid {our_election_uuid} vs {actual_election_uuid} ")
      return False

    # check proofs on all of answers
    for question_num in range(len(election.questions)):
      ea = self.encrypted_answers[question_num]

      question = election.questions[question_num]
      min_answers = 0
      if 'min' in question:
        min_answers = question['min']
        
      if not ea.verify(election.public_key, min=min_answers, max=question['max'],
                       election_hash=actual_election_hash, question_num=question_num):
        return False
        
    return True
    
  @classmethod
  def fromElectionAndAnswers(cls, election, answers):
    pk = election.public_key

    # each answer is an index into the answer array
    encrypted_answers = [EncryptedAnswer.fromElectionAndAnswer(election, answer_num, answers[answer_num]) for answer_num in range(len(answers))]
    election_datatype = getattr(election, 'datatype', 'legacy/Election')
    return_val = cls(datatype=election_datatype.replace('Election', 'EncryptedVote'))
    return_val.encrypted_answers = encrypted_answers
    return_val.election_hash = _election_hash_fresh(election)
    return_val.election_uuid = election.uuid

    return return_val
    

class DLogTable(object):
  """
  Keeping track of discrete logs
  """
  
  def __init__(self, base, modulus):
    self.dlogs = {}
    self.dlogs[1] = 0
    self.last_dlog_result = 1
    self.counter = 0
    
    self.base = base
    self.modulus = modulus
    
  def increment(self):
    self.counter += 1
    
    # new value
    new_value = (self.last_dlog_result * self.base) % self.modulus
    
    # record the discrete log
    self.dlogs[new_value] = self.counter
    
    # record the last value
    self.last_dlog_result = new_value
    
  def precompute(self, up_to):
    while self.counter < up_to:
      self.increment()
  
  def lookup(self, value):
    return self.dlogs.get(value, None)
      
    
class Tally(WorkflowObject):
  """
  A running homomorphic tally
  """

  @property
  def datatype(self):
    return self._datatype

  @datatype.setter
  def datatype(self, value):
    self._datatype = value
  
  def __init__(self, *args, **kwargs):
    super(Tally, self).__init__()
    
    election = kwargs.get('election',None)
    election_datatype = getattr(election, 'datatype', 'legacy/Election') if election else 'legacy/Election'
    self._datatype = kwargs.get('datatype') or election_datatype.replace('Election', 'Tally')
    self.tally = None
    self.num_tallied = 0    

    self._ec_accumulators = None
    if election:
      self.init_election(election)
      if _is_ec_obj(self.public_key):
        self._ec_accumulators = [
          [crypto_ec._TallyCellAccumulator(self.public_key) for a in q['answers']]
          for q in self.questions
        ]
        self.tally = [[self.public_key.identity_ciphertext() for a in q['answers']] for q in self.questions]
      else:
        self.tally = [[0 for a in q['answers']] for q in self.questions]
    else:
      self.questions = None
      self.public_key = None
      self.tally = None

  def finalize_tally(self):
    """Materialize immutable ECCiphertext cells from in-place EC accumulators."""
    if self._ec_accumulators is not None:
      self.tally = [[acc.to_ciphertext() for acc in q] for q in self._ec_accumulators]

  def init_election(self, election):
    """
    given the election, initialize some params
    """
    self.election = election
    self.questions = election.questions
    self.public_key = election.public_key
    
  def add_vote_batch(self, encrypted_votes, verify_p=True):
    """
    Add a batch of votes. Eventually, this will be optimized to do an aggregate proof verification
    rather than a whole proof verif for each vote.
    """
    for vote in encrypted_votes:
      self.add_vote(vote, verify_p)
    
  def add_vote(self, encrypted_vote, verify_p=True):
    # checked even when proofs are skipped, so a malformed vote can't half-update the tally
    if not encrypted_vote.matches_questions(self.questions):
      raise ValueError('Vote does not match the election questions')

    # do we verify?
    if verify_p:
      if not encrypted_vote.verify(self.election):
        raise Exception('Bad Vote')

    # for each question
    if self._ec_accumulators is not None:
      for question_num in range(len(self.questions)):
        answers = self.questions[question_num]['answers']
        choices = encrypted_vote.encrypted_answers[question_num].choices
        acc_row = self._ec_accumulators[question_num]
        for answer_num in range(len(answers)):
          choice = choices[answer_num]
          choice.pk = self.public_key
          acc_row[answer_num].add(choice)
      self.num_tallied += 1
      self.finalize_tally()
      return

    for question_num in range(len(self.questions)):
      question = self.questions[question_num]
      answers = question['answers']
      
      # for each possible answer to each question
      for answer_num in range(len(answers)):
        # do the homomorphic addition into the tally
        enc_vote_choice = encrypted_vote.encrypted_answers[question_num].choices[answer_num]
        enc_vote_choice.pk = self.public_key
        self.tally[question_num][answer_num] = encrypted_vote.encrypted_answers[question_num].choices[answer_num] * self.tally[question_num][answer_num]

    self.num_tallied += 1

  def add_vote_fast(self, encrypted_vote):
    """
    Accumulate an already-verified vote in place without materializing intermediate
    affine cells on every vote; caller invokes finalize_tally() once after the loop.
    """
    if not encrypted_vote.matches_questions(self.questions):
      raise ValueError('Vote does not match the election questions')

    if self._ec_accumulators is not None:
      for question_num in range(len(self.questions)):
        answers = self.questions[question_num]['answers']
        choices = encrypted_vote.encrypted_answers[question_num].choices
        acc_row = self._ec_accumulators[question_num]
        for answer_num in range(len(answers)):
          choice = choices[answer_num]
          choice.pk = self.public_key
          acc_row[answer_num].add(choice)
      self.num_tallied += 1
      return

    self.add_vote(encrypted_vote, verify_p=False)

  def decryption_factors_and_proofs(self, sk, election_hash=None):
    """
    returns an array of decryption factors and a corresponding array of decryption proofs.
    makes the decryption factors into strings, for general Helios / JS compatibility.
    """
    is_ec = _is_ec_obj(sk)
    if is_ec and election_hash is None:
      election_hash = _election_hash_fresh(self.election)

    # for all choices of all questions (double list comprehension)
    decryption_factors = []
    decryption_proof = []
    
    for question_num, question in enumerate(self.questions):
      answers = question['answers']
      question_factors = []
      question_proof = []

      for answer_num, answer in enumerate(answers):
        # do decryption and proof of it
        if is_ec:
          dec_factor, proof = sk.decryption_factor_and_proof(
            self.tally[question_num][answer_num], election_hash, question_num, answer_num
          )
        else:
          dec_factor, proof = sk.decryption_factor_and_proof(self.tally[question_num][answer_num])

        # look up appropriate discrete log
        # this is the string conversion
        question_factors.append(dec_factor)
        question_proof.append(proof)
        
      decryption_factors.append(question_factors)
      decryption_proof.append(question_proof)
    
    return decryption_factors, decryption_proof
    
  def decrypt_and_prove(self, sk, discrete_logs=None):
    """
    returns an array of tallies and a corresponding array of decryption proofs.
    """
    
    # who's keeping track of discrete logs?
    if not discrete_logs:
      discrete_logs = self.discrete_logs
      
    # for all choices of all questions (double list comprehension)
    decrypted_tally = []
    decryption_proof = []
    
    for question_num in range(len(self.questions)):
      question = self.questions[question_num]
      answers = question['answers']
      question_tally = []
      question_proof = []

      for answer_num in range(len(answers)):
        # do decryption and proof of it
        plaintext, proof = sk.prove_decryption(self.tally[question_num][answer_num])

        # look up appropriate discrete log
        question_tally.append(discrete_logs[plaintext])
        question_proof.append(proof)
        
      decrypted_tally.append(question_tally)
      decryption_proof.append(question_proof)
    
    return decrypted_tally, decryption_proof
  
  def verify_decryption_proofs(self, decryption_factors, decryption_proofs, public_key, challenge_generator=None, election_hash=None):
    """
    decryption_factors is a list of lists of dec factors
    decryption_proofs are the corresponding proofs
    public_key is, of course, the public key of the trustee
    """
    if _is_ec_obj(public_key):
      if election_hash is None:
        if not hasattr(self, 'election') or self.election is None:
          return False
        election_hash = _election_hash_fresh(self.election)
      if len(decryption_factors) != len(self.tally) or len(decryption_proofs) != len(self.tally):
        return False
      for q_num, q in enumerate(self.tally):
        if len(decryption_factors[q_num]) != len(q) or len(decryption_proofs[q_num]) != len(q):
          return False
        for a_num, answer_tally in enumerate(q):
          if not public_key.verify_decryption_factor(
            answer_tally,
            decryption_factors[q_num][a_num],
            decryption_proofs[q_num][a_num],
            election_hash, q_num, a_num
          ):
            return False
      return True

    # go through each one
    for q_num, q in enumerate(self.tally):
      for a_num, answer_tally in enumerate(q):
        # parse the proof
        #proof = algs.EGZKProof.fromJSONDict(decryption_proofs[q_num][a_num])
        proof = decryption_proofs[q_num][a_num]
        dec_factor = int(decryption_factors[q_num][a_num])

        # the factor must be in the order-q subgroup
        if not (1 < dec_factor < public_key.p and pow(dec_factor, public_key.q, public_key.p) == 1):
          return False

        # check that g, alpha, y, dec_factor is a DH tuple
        if not proof.verify(public_key.g, answer_tally.alpha, public_key.y, dec_factor, public_key.p, public_key.q, challenge_generator):
          return False
    
    return True
    
  def decrypt_from_factors(self, decryption_factors, public_key):
    """
    decrypt a tally given decryption factors
    
    The decryption factors are a list of decryption factor sets, for each trustee.
    Each decryption factor set is a list of lists of decryption factors (questions/answers).
    """
    
    # pre-compute a dlog table
    if _is_ec_obj(public_key):
      dlog_table = crypto_ec.ECDLogTable(public_key.curve)
    else:
      dlog_table = DLogTable(base = public_key.g, modulus = public_key.p)
    dlog_table.precompute(self.num_tallied)
    
    result = []
    
    # go through each one
    for q_num, q in enumerate(self.tally):
      q_result = []

      for a_num, a in enumerate(q):
        # coalesce the decryption factors into one list
        dec_factor_list = [df[q_num][a_num] for df in decryption_factors]
        raw_value = self.tally[q_num][a_num].decrypt(dec_factor_list, public_key)
        
        q_result.append(dlog_table.lookup(raw_value))

      result.append(q_result)
    
    return result

  def _process_value_in(self, field_name, field_value):
    if field_name == 'tally':
      return [[algs.EGCiphertext.fromJSONDict(a) for a in q] for q in field_value]
      
  def _process_value_out(self, field_name, field_value):
    if field_name == 'tally':
      return [[a.toJSONDict() for a in q] for q in field_value]    
        
