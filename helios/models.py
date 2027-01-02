# -*- coding: utf-8 -*-
"""
Data Objects for Helios.

Ben Adida
(ben@adida.net)
"""

import codecs
import csv
import datetime
import uuid

import nh3
from django.conf import settings
from django.db import models, transaction
from django.utils.html import format_html, format_html_join
from validate_email import validate_email

from helios import datatypes
from helios import utils
from helios.datatypes.djangofield import LDObjectField
# useful stuff in helios_auth
from helios_auth.jsonfield import JSONField
from helios_auth.models import User, AUTH_SYSTEMS
from .crypto import algs, ec as crypto_ec, electionalgs
from .crypto.elgamal import Cryptosystem
from .crypto.utils import random, hash_b64


class HeliosModel(models.Model, datatypes.LDObjectContainer):
  class Meta:
    abstract = True

class ElectionManager(models.Manager):
  """
  Custom manager that filters out soft-deleted elections by default.
  Use Election.objects_with_deleted.all() to include deleted elections.
  """
  def get_queryset(self):
    return super().get_queryset().filter(deleted_at__isnull=True)

class TallyDecryptionError(Exception):
  """
  Raised when the trustees' decryption factors don't decrypt the tally.
  """
  pass


def result_is_complete(result):
  """
  True when result has a count for every answer. Answers whose decrypted
  value isn't in the discrete-log table come back as None.
  """
  return bool(result) and all(count is not None for question in result for count in question)


class Election(HeliosModel):
  admin = models.ForeignKey(User, on_delete=models.CASCADE)

  # additional administrators with equal privileges to the creator
  admins = models.ManyToManyField(User, related_name='elections_administered', blank=True)

  uuid = models.CharField(max_length=50, null=False)

  # keep track of the type and version of election, which will help dispatch to the right
  # code, both for crypto and serialization
  # legacy elections have datatype "legacy/Election"; EC elections use "2026/p384/Election" or "2026/p521/Election"
  datatype = models.CharField(max_length=250, null=False, default="legacy/Election")

  short_name = models.CharField(max_length=100, unique=True)
  name = models.CharField(max_length=250)

  ELECTION_TYPES = (
    ('election', 'Election'),
    ('referendum', 'Referendum')
    )

  election_type = models.CharField(max_length=250, null=False, default='election', choices = ELECTION_TYPES)
  private_p = models.BooleanField(default=False, null=False)

  description = models.TextField()
  public_key = LDObjectField(type_hint = 'legacy/EGPublicKey',
                             dynamic_type = True,
                             null=True)
  private_key = LDObjectField(type_hint = 'legacy/EGSecretKey',
                              dynamic_type = True,
                              null=True)

  questions = LDObjectField(type_hint = 'legacy/Questions',
                            null=True)

  # eligibility is a JSON field, which lists auth_systems and eligibility details for that auth_system, e.g.
  # [{'auth_system': 'cas', 'constraint': [{'year': 'u12'}, {'year':'u13'}]}, {'auth_system' : 'password'}, {'auth_system' : 'openid', 'constraint': [{'host':'http://myopenid.com'}]}]
  eligibility = LDObjectField(type_hint = 'legacy/Eligibility',
                              null=True)

  # open registration?
  # this is now used to indicate the state of registration,
  # whether or not the election is frozen
  openreg = models.BooleanField(default=False)

  # featured election?
  featured_p = models.BooleanField(default=False, db_index=True)

  # voter aliases?
  use_voter_aliases = models.BooleanField(default=False)

  # auditing is not for everyone
  use_advanced_audit_features = models.BooleanField(default=True, null=False)

  # randomize candidate order?
  randomize_answer_order = models.BooleanField(default=False, null=False)

  # where votes should be cast
  cast_url = models.CharField(max_length = 500)

  # dates at which this was touched
  created_at = models.DateTimeField(auto_now_add=True)
  modified_at = models.DateTimeField(auto_now_add=True)

  # dates at which things happen for the election
  frozen_at = models.DateTimeField(auto_now_add=False, default=None, null=True)
  archived_at = models.DateTimeField(auto_now_add=False, default=None, null=True)

  # soft delete timestamp - null means not deleted, non-null means deleted at that time
  deleted_at = models.DateTimeField(auto_now_add=False, default=None, null=True, db_index=True)

  # dates for the election steps, as scheduled
  # these are always UTC
  registration_starts_at = models.DateTimeField(auto_now_add=False, default=None, null=True)
  voting_starts_at = models.DateTimeField(auto_now_add=False, default=None, null=True)
  voting_ends_at = models.DateTimeField(auto_now_add=False, default=None, null=True)

  # if this is non-null, then a complaint period, where people can cast a quarantined ballot.
  # we do NOT call this a "provisional" ballot, since provisional implies that the voter has not
  # been qualified. We may eventually add this, but it can't be in the same CastVote table, which
  # is tied to a voter.
  complaint_period_ends_at = models.DateTimeField(auto_now_add=False, default=None, null=True)

  tallying_starts_at = models.DateTimeField(auto_now_add=False, default=None, null=True)

  # dates when things were forced to be performed
  voting_started_at = models.DateTimeField(auto_now_add=False, default=None, null=True)
  voting_extended_until = models.DateTimeField(auto_now_add=False, default=None, null=True)
  voting_ended_at = models.DateTimeField(auto_now_add=False, default=None, null=True)
  tallying_started_at = models.DateTimeField(auto_now_add=False, default=None, null=True)
  tallying_finished_at = models.DateTimeField(auto_now_add=False, default=None, null=True)
  tallies_combined_at = models.DateTimeField(auto_now_add=False, default=None, null=True)

  # we want to explicitly release results
  result_released_at = models.DateTimeField(auto_now_add=False, default=None, null=True)

  # the hash of all voters (stored for large numbers)
  voters_hash = models.CharField(max_length=100, null=True)

  # encrypted tally, each a JSON string
  # used only for homomorphic tallies
  encrypted_tally = LDObjectField(type_hint = 'legacy/Tally',
                                  dynamic_type = True,
                                  null=True)

  # results of the election
  result = LDObjectField(type_hint = 'legacy/Result',
                         null=True)

  # decryption proof, a JSON object
  # no longer needed since it's all trustees
  result_proof = JSONField(null=True)

  # help email
  help_email = models.EmailField(null=True)

  # downloadable election info
  election_info_url = models.CharField(max_length=300, null=True)

  # Custom managers
  objects = ElectionManager()  # default manager excludes deleted elections
  objects_with_deleted = models.Manager()  # includes all elections

  class Meta:
    app_label = 'helios'

  @property
  def curve(self):
    return crypto_ec.curve_for_datatype(self.datatype)

  @property
  def is_ec(self):
    return self.curve is not None

  def compute_hash(self):
    """Compute the election hash fresh, never from a stale cached LDObject."""
    return datatypes.LDObject.instantiate(self).hash

  def get_cryptosystem(self, legacy_params=None):
    if self.is_ec:
      return crypto_ec.ECCryptosystem(self.curve)
    return legacy_params

  def __init__(self, *args, **kwargs):
    super(Election, self).__init__(*args, **kwargs)
    # Read from __dict__ directly so .defer('datatype') / .only(...) never triggers an extra query.
    self._loaded_datatype = self.__dict__.get('datatype') if self.pk is not None else None

  def save(self, *args, **kwargs):
    if self.pk is not None and not self._state.adding and 'datatype' in self.__dict__:
      original = self._loaded_datatype
      if original is None:
        original = Election.objects_with_deleted.filter(pk=self.pk).values_list('datatype', flat=True).first()
      if original is not None and original != self.datatype:
        raise ValueError("Election datatype cannot be changed after creation (%r -> %r)" % (original, self.datatype))
    super(Election, self).save(*args, **kwargs)
    if 'datatype' in self.__dict__:
      self._loaded_datatype = self.__dict__['datatype']

  # metadata for the election
  @property
  def metadata(self):
    return {
      'help_email': self.help_email or 'help@heliosvoting.org',
      'private_p': self.private_p,
      'use_advanced_audit_features': self.use_advanced_audit_features,
      'randomize_answer_order': self.randomize_answer_order
      }

  @property
  def pretty_type(self):
    return dict(self.ELECTION_TYPES)[self.election_type]

  @property
  def num_cast_votes(self):
    return self.voter_set.exclude(vote=None).count()

  @property
  def num_pending_votes(self):
    """
    Count votes that have been cast but not yet verified or invalidated.
    These are votes still waiting in the queue to be processed.
    Excludes quarantined votes which are intentionally held.
    """
    return CastVote.objects.filter(
      voter__election=self,
      verified_at=None,
      invalidated_at=None,
      quarantined_p=False
    ).count()

  @property
  def num_voters(self):
    return self.voter_set.count()

  @property
  def num_trustees(self):
    return self.trustee_set.count()

  @property
  def last_alias_num(self):
    """
    FIXME: we should be tracking alias number, not the V* alias which then
    makes things a lot harder
    """
    if not self.use_voter_aliases:
      return None

    return utils.one_val_raw_sql("select max(cast(substr(alias, 2) as integer)) from " + Voter._meta.db_table + " where election_id = %s", [self.id]) or 0

  @property
  def encrypted_tally_hash(self):
    if not self.encrypted_tally:
      return None

    return hash_b64(self.encrypted_tally.toJSON())

  @property
  def is_archived(self):
    return self.archived_at is not None

  @property
  def is_deleted(self):
    return self.deleted_at is not None

  @property
  def description_bleached(self):
    return nh3.clean(self.description,
                     tags={'a', 'abbr', 'acronym', 'b', 'blockquote', 'code', 'em', 'i', 'li', 'ol', 'strong', 'ul',
                           'p', 'h2', 'h3', 'h4', 'h5', 'br', 'u'},
                     attributes={'a': {'href', 'title'}, 'abbr': {'title'}, 'acronym': {'title'}},
                     url_schemes={'http', 'https', 'mailto'},
                     link_rel=None,
                     )

  @classmethod
  def get_featured(cls):
    return cls.objects.filter(featured_p = True).order_by('short_name')

  @classmethod
  def get_or_create(cls, **kwargs):
    return cls.objects.get_or_create(short_name = kwargs['short_name'], defaults=kwargs)

  @classmethod
  def get_by_user_as_admin(cls, user, archived_p=None, limit=None):
    from django.db.models import Q
    # Include elections where user is the creator (admin) OR in the admins list
    query = cls.objects.filter(Q(admin=user) | Q(admins=user)).distinct()
    if archived_p is True:
      query = query.exclude(archived_at= None)
    if archived_p is False:
      query = query.filter(archived_at= None)
    query = query.order_by('-created_at')
    if limit:
      return query[:limit]
    else:
      return query

  @classmethod
  def get_by_user_as_voter(cls, user, archived_p=None, limit=None):
    query = cls.objects.filter(voter__user = user)
    if archived_p is True:
      query = query.exclude(archived_at= None)
    if archived_p is False:
      query = query.filter(archived_at= None)
    query = query.order_by('-created_at')
    if limit:
      return query[:limit]
    else:
      return query

  @classmethod
  def get_by_uuid(cls, uuid, include_deleted=False):
    try:
      manager = cls.objects_with_deleted if include_deleted else cls.objects
      return manager.select_related().get(uuid=uuid)
    except cls.DoesNotExist:
      return None

  @classmethod
  def get_by_short_name(cls, short_name, include_deleted=False):
    try:
      manager = cls.objects_with_deleted if include_deleted else cls.objects
      return manager.get(short_name=short_name)
    except cls.DoesNotExist:
      return None

  def save_questions_safely(self, questions):
    """
    Because Django doesn't let us override properties in a Pythonic way... doing the brute-force thing.
    """
    # verify all the answer_urls
    for q in questions:
      for answer_url in q['answer_urls']:
        if not answer_url or answer_url == "":
          continue

        # abort saving if bad URL
        if not (answer_url[:7] == "http://" or answer_url[:8]== "https://"):
          return False

    self.questions = questions
    return True

  def add_voters_file(self, uploaded_file):
    """
    expects a django uploaded_file data structure, which has filename, content, size...
    """
    voter_file_content_bytes = uploaded_file.read()

    # usually it's utf-8 encoded (maybe with a BOM), sometimes UTF-16 (Excel's
    # "Unicode" export), and occasionally latin-1
    if voter_file_content_bytes.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
      voter_file_content = voter_file_content_bytes.decode('utf-16')
    else:
      try:
        voter_file_content = voter_file_content_bytes.decode('utf-8-sig')
      except UnicodeDecodeError:
        voter_file_content = voter_file_content_bytes.decode('latin-1')

    # Postgres can't store NUL characters in a text field, and they never belong in a CSV
    voter_file_content = voter_file_content.replace('\x00', '')

    new_voter_file = VoterFile(election = self, voter_file_content = voter_file_content)
    new_voter_file.save()

    self.append_log(ElectionLog.VOTER_FILE_ADDED)
    return new_voter_file

  def user_eligible_p(self, user):
    """
    Checks if a user is eligible for this election.
    """
    # registration closed, then eligibility doesn't come into play
    if not self.openreg:
      return False

    if self.eligibility is None:
      return True

    # is the user eligible for one of these cases?
    for eligibility_case in self.eligibility:
      if user.is_eligible_for(eligibility_case):
        return True

    return False

  def eligibility_constraint_for(self, user_type):
    if not self.eligibility:
      return []

    # constraints that are relevant
    relevant_constraints = [constraint['constraint'] for constraint in self.eligibility if constraint['auth_system'] == user_type and 'constraint' in constraint]
    if len(relevant_constraints) > 0:
      return relevant_constraints[0]
    else:
      return []

  def eligibility_category_id(self, user_type):
    "when eligibility is by category, this returns the category_id"
    if not self.eligibility:
      return None

    constraint_for = self.eligibility_constraint_for(user_type)
    if len(constraint_for) > 0:
      constraint = constraint_for[0]
      return AUTH_SYSTEMS[user_type].eligibility_category_id(constraint)
    else:
      return None

  @property
  def pretty_eligibility(self):
    if not self.eligibility:
      return "Anyone can vote."
    else:
      items = []

      for constraint in self.eligibility:
        if 'constraint' in constraint:
          for one_constraint in constraint['constraint']:
            items.append((AUTH_SYSTEMS[constraint['auth_system']].pretty_eligibility(one_constraint),))
        else:
          items.append((" any %s user" % constraint['auth_system'],))

      return format_html("<ul>{}</ul>", format_html_join("", "<li>{}</li>", items))

  @property
  def voting_start_at(self):
    voting_start_at = self.voting_starts_at
    if voting_start_at and self.frozen_at:
      voting_start_at = max(voting_start_at, self.frozen_at)
    return voting_start_at

  @property
  def voting_end_at(self):
    voting_end_at = self.voting_ends_at
    if voting_end_at and self.voting_extended_until:
      voting_end_at = max(voting_end_at, self.voting_extended_until)
    if voting_end_at and self.voting_ended_at:
      voting_end_at = min(voting_end_at, self.voting_ended_at)
    return voting_end_at

  def voting_has_started(self):
    """
    has voting begun? voting begins if the election is frozen, at the prescribed date or at the date that voting was forced to start
    """
    return self.frozen_at is not None and (self.voting_starts_at is None or (datetime.datetime.utcnow() >= (self.voting_started_at or self.voting_starts_at)))

  def voting_has_stopped(self):
    """
    has voting stopped? if tally computed, yes, otherwise if we have passed the date voting was manually stopped at,
    or failing that the date voting was extended until, or failing that the date voting is scheduled to end at.
    """
    voting_end = self.voting_ended_at or self.voting_extended_until or self.voting_ends_at
    return (voting_end is not None and datetime.datetime.utcnow() >= voting_end) or self.encrypted_tally

  @property
  def issues_before_freeze(self):
    issues = []
    if self.questions is None or len(self.questions) == 0:
      issues.append(
        {'type': 'questions',
         'action': "add questions to the ballot"}
        )

    trustees = Trustee.get_by_election(self)
    if len(trustees) == 0:
      issues.append({
          'type': 'trustees',
          'action': "add at least one trustee"
          })

    for t in trustees:
      if t.public_key is None:
        issues.append({
            'type': 'trustee keypairs',
            'action': 'have trustee %s generate a keypair' % t.name
            })

    if self.voter_set.count() == 0 and not self.openreg:
      issues.append({
          "type" : "voters",
          "action" : 'enter your voter list (or open registration to the public)'
          })

    return issues

  def can_send_voter_emails(self):
    """
    Check if voter emails can be sent for this election.
    Returns a tuple: (can_send: bool, reason: str|None)

    If can_send is True, reason will be None.
    If can_send is False, reason will explain why emails are disabled.
    """
    # Check if election was tallied more than configured weeks ago
    if self.tallying_finished_at:
      cutoff_date = datetime.datetime.utcnow() - datetime.timedelta(weeks=settings.HELIOS_VOTER_EMAIL_CUTOFF_WEEKS)
      if self.tallying_finished_at < cutoff_date:
        weeks = settings.HELIOS_VOTER_EMAIL_CUTOFF_WEEKS
        return (False, f"Election was tallied more than {weeks} week{'s' if weeks != 1 else ''} ago")

    # Add more reasons here in the future

    return (True, None)

  LEGACY_CRYPTO_DATATYPES = ('legacy/Election',)

  def is_legacy_crypto(self):
    return self.datatype in self.LEGACY_CRYPTO_DATATYPES

  def _legacy_closed_at(self, now, cutoff_days):
    """
    Return the monotonic UTC closure timestamp for this election, or None if it has not closed.
    Requires frozen_at so unfrozen drafts with stale scheduled dates are never treated as closed.
    Computes the earliest closure evidence (tallying, voting_ended_at, passed scheduled end,
    result_released_at, or created_at if encrypted_tally exists without timestamps) so later
    events cannot reopen an expired gate. Honours result_released_at only if results were
    released before the cutoff window elapsed from that earliest closure timestamp.
    Does not use archived_at, which is a reversible admin toggle that does not close voting.
    """
    if not self.frozen_at:
      return None

    candidates = []
    for ts in (
        self.tallying_started_at,
        self.voting_ended_at,
        self.tallies_combined_at,
        self.tallying_finished_at,
    ):
      if ts is not None:
        candidates.append(ts)

    scheduled_end = self.voting_extended_until or self.voting_ends_at
    if scheduled_end is not None and now >= scheduled_end:
      candidates.append(scheduled_end)

    if not candidates and self.encrypted_tally:
      candidates.append(self.created_at)

    if self.result_released_at is not None:
      candidates.append(self.result_released_at)

    if not candidates:
      return None

    earliest = min(candidates)
    if (
        self.result_released_at is not None
        and self.result_released_at < earliest + datetime.timedelta(days=cutoff_days)
    ):
      return self.result_released_at
    return earliest

  def _past_legacy_closure_cutoff(self, cutoff_days):
    if not self.is_legacy_crypto() or cutoff_days is None:
      return False
    now = datetime.datetime.utcnow()
    closed_at = self._legacy_closed_at(now, cutoff_days)
    if closed_at is None:
      return False
    return closed_at <= now - datetime.timedelta(days=cutoff_days)

  def ballot_ciphertexts_public(self):
    """
    Check if individual cast ballot ciphertexts may be served.
    Returns (allowed: bool, reason: str|None). Applies to all users, including admins.
    """
    days = settings.HELIOS_LEGACY_BALLOT_CIPHERTEXT_CUTOFF_DAYS
    if self._past_legacy_closure_cutoff(days):
      return (
          False,
          f"Individual ballot ciphertexts are no longer available more than {days} day{'s' if days != 1 else ''} after a closed legacy election",
      )
    return (True, None)

  def voter_identities_public(self):
    """
    Check if voter identities (name, login, email, voter_id_hash) may be served.
    Returns (allowed: bool, reason: str|None). Applies to all users, including admins.
    """
    days = settings.HELIOS_LEGACY_VOTER_IDENTITY_CUTOFF_DAYS
    if self._past_legacy_closure_cutoff(days):
      return (
          False,
          f"Voter identities are no longer available more than {days} day{'s' if days != 1 else ''} after a closed legacy election",
      )
    return (True, None)

  def can_modify_voters(self):
    """
    Check if voter modifications (uploads, deletions) are allowed for this election.
    Returns a tuple: (allowed: bool, reason: str|None)

    Voter modifications are blocked once tallying has started,
    as changing voters after vote counting would compromise election integrity.
    """
    if self.encrypted_tally:
      return (False, "Election has been tallied")

    if self.tallying_started_at:
      return (False, "Tallying has started")

    return (True, None)

  def ready_for_tallying(self):
    return datetime.datetime.utcnow() >= self.tallying_starts_at

  def compute_tally(self):
    """
    tally the election, assuming votes already verified
    """
    tally = self.init_tally()
    # one transaction keeps the server-side cursor on one connection (needed under PgBouncer transaction pooling)
    with transaction.atomic():
      for voter in self.voter_set.exclude(vote=None).iterator(chunk_size=500):
        # Reuse `self` instead of select_related('election') so we don't transfer
        # and re-parse the election row for every voter.
        voter.election = self
        tally.add_vote_fast(voter.vote)
    tally.finalize_tally()

    self.encrypted_tally = tally
    self.save(update_fields=['encrypted_tally'])

  def ready_for_decryption(self):
    return self.encrypted_tally is not None

  def ready_for_decryption_combination(self):
    """
    do we have a tally from all trustees?
    """
    for t in Trustee.get_by_election(self):
      if not t.decryption_factors:
        return False

    return True

  def release_result(self):
    """
    release the result that should already be computed
    """
    if not self.has_complete_result or self.result_released_at:
      return

    self.result_released_at = datetime.datetime.utcnow()

  def combine_decryptions(self):
    """
    combine all of the decryption results
    """

    # gather the decryption factors
    trustees = Trustee.get_by_election(self)
    decryption_factors = [t.decryption_factors for t in trustees]

    result = self.encrypted_tally.decrypt_from_factors(decryption_factors, self.public_key)

    # a count the discrete-log table can't find comes back as None: the
    # combined factors don't decrypt the tally, so there is no result to keep
    if not result_is_complete(result):
      raise TallyDecryptionError("the trustees' decryption factors do not decrypt the tally")

    self.result = result

    self.append_log(ElectionLog.DECRYPTIONS_COMBINED)

    self.save()

  def generate_voters_hash(self):
    """
    look up the list of voters, make a big file, and hash it
    """

    # FIXME: for now we don't generate this voters hash:
    return

    if self.openreg:
      self.voters_hash = None
    else:
      voters = Voter.get_by_election(self)
      voters_json = utils.to_json([v.toJSONDict() for v in voters])
      self.voters_hash = hash_b64(voters_json)

  def increment_voters(self):
    ## FIXME
    return 0

  def increment_cast_votes(self):
    ## FIXME
    return 0

  def voter_auth_systems(self):
    """
    The auth systems this election's voters can log in with, in AUTH_ENABLED_SYSTEMS
    order. Computed from the current voter list rather than stored at freeze time,
    since voters can still be added after the election is frozen.
    """
    systems = set(self.voter_set.exclude(user=None).values_list('user__user_type', flat=True))
    if self.voter_set.filter(user=None).exists():
      systems.add('password')

    # open registration: whoever the eligibility rules admit can also log in and
    # register, except with password, which can't self-register
    if self.openreg:
      if self.eligibility:
        systems.update(e['auth_system'] for e in self.eligibility if e['auth_system'] != 'password')
      else:
        systems.update(s for s in settings.AUTH_ENABLED_SYSTEMS if s != 'password')

    return [s for s in settings.AUTH_ENABLED_SYSTEMS if s in systems]

  def freeze(self):
    """
    election is frozen when the voter registration, questions, and trustees are finalized
    """
    if len(self.issues_before_freeze) > 0:
      raise Exception("cannot freeze an election that has issues")

    with transaction.atomic():
      # hold the election row while reading the trustees' keys, so a trustee
      # key upload (which takes the same lock) can't land in between
      Election.objects.select_for_update().filter(pk=self.pk).first()

      self.frozen_at = datetime.datetime.utcnow()

      # voters hash
      self.generate_voters_hash()

      # public key for trustees
      trustees = list(Trustee.get_by_election(self))
      combined_pk = trustees[0].public_key
      for t in trustees[1:]:
        combined_pk = combined_pk * t.public_key

      if self.is_ec:
        combined_pk.validate()

      self.public_key = combined_pk
      self.__dict__.pop('_ld_object', None)

      # log it
      self.append_log(ElectionLog.FROZEN)

      self.save()

  def soft_delete(self):
    """
    Soft delete the election by setting deleted_at timestamp.
    The election will be hidden from default queries.
    """
    self.deleted_at = datetime.datetime.utcnow()
    self.append_log(ElectionLog.DELETED)
    self.save()

  def undelete(self):
    """
    Restore a soft-deleted election by clearing deleted_at.
    """
    self.deleted_at = None
    self.append_log(ElectionLog.UNDELETED)
    self.save()

  def generate_trustee(self, params=None):
    """
    generate a trustee including the secret key,
    thus a helios-based trustee
    :type params: Cryptosystem
    """
    if self.is_ec:
      if params is not None and getattr(params, 'is_ec', False):
        if params.curve != self.curve:
          raise ValueError("Cryptosystem curve %s does not match election curve %s" % (params.curve, self.curve))
        cs = params
      else:
        cs = crypto_ec.ECCryptosystem(self.curve)
      keypair = cs.generate_keypair()

      trustee = Trustee(election = self)
      trustee.uuid = str(uuid.uuid4())
      trustee.name = settings.DEFAULT_FROM_NAME
      trustee.email = settings.DEFAULT_FROM_EMAIL
      trustee.public_key = keypair.pk
      trustee.secret_key = keypair.sk

      pk_datatype = self.datatype.replace('Election', 'EGPublicKey')
      trustee.public_key_hash = datatypes.LDObject.instantiate(trustee.public_key, datatype=pk_datatype).hash
      trustee.pok = trustee.secret_key.prove_sk(str(self.uuid), str(trustee.uuid))
      trustee.save()
      return

    if getattr(params, 'is_ec', False):
      raise ValueError("Cannot use EC cryptosystem for legacy election")

    # FIXME: generate the keypair
    keypair = params.generate_keypair()

    # create the trustee
    trustee = Trustee(election = self)
    trustee.uuid = str(uuid.uuid4())
    trustee.name = settings.DEFAULT_FROM_NAME
    trustee.email = settings.DEFAULT_FROM_EMAIL
    trustee.public_key = keypair.pk
    trustee.secret_key = keypair.sk

    # FIXME: is this at the right level of abstraction?
    trustee.public_key_hash = datatypes.LDObject.instantiate(trustee.public_key, datatype='legacy/EGPublicKey').hash

    trustee.pok = trustee.secret_key.prove_sk(algs.DLog_challenge_generator)

    trustee.save()

  def get_helios_trustee(self):
    trustees_with_sk = self.trustee_set.exclude(secret_key = None)
    if len(trustees_with_sk) > 0:
      return trustees_with_sk[0]
    else:
      return None

  def has_helios_trustee(self):
    return self.get_helios_trustee() is not None

  def helios_trustee_decrypt(self):
    tally = self.encrypted_tally
    tally.init_election(self)

    trustee = self.get_helios_trustee()
    if self.is_ec:
      factors, proof = tally.decryption_factors_and_proofs(trustee.secret_key, election_hash=self.compute_hash())
    else:
      factors, proof = tally.decryption_factors_and_proofs(trustee.secret_key)

    trustee.decryption_factors = factors
    trustee.decryption_proofs = proof
    trustee.save()

  def append_log(self, text):
    item = ElectionLog(election = self, log=text, at=datetime.datetime.utcnow())
    item.save()
    return item

  def get_log(self):
    return self.electionlog_set.order_by('-at')

  @property
  def url(self):
    import helios.views
    return helios.views.get_election_url(self)

  def init_tally(self):
    # FIXME: create the right kind of tally
    from helios.workflows import homomorphic
    return homomorphic.Tally(election=self)

  @property
  def registration_status_pretty(self):
    if self.openreg:
      return "Open"
    else:
      return "Closed"

  @classmethod
  def one_question_winner(cls, question, result, num_cast_votes):
    """
    determining the winner for one question
    """
    return electionalgs.one_question_winner(question, result, num_cast_votes)

  @property
  def winners(self):
    """
    Depending on the type of each question, determine the winners
    returns an array of winners for each question, aka an array of arrays.
    assumes that if there is a max to the question, that's how many winners there are.
    """
    return [self.one_question_winner(self.questions[i], self.result[i], self.num_cast_votes) for i in range(len(self.questions))]

  @property
  def has_complete_result(self):
    return result_is_complete(self.result)

  @property
  def pretty_result(self):
    if not self.has_complete_result:
      return None

    raw_result = self.result
    prettified_result = []

    # loop through questions
    for i in range(len(self.questions)):
      q = self.questions[i]
      winners, tied = electionalgs.one_question_result(q, raw_result[i], self.num_cast_votes)
      pretty_question = []

      # go through answers
      for j in range(len(q['answers'])):
        a = q['answers'][j]
        count = raw_result[i][j]
        pretty_question.append({'answer': a, 'count': count, 'winner': (j in winners), 'tied': (j in tied)})

      prettified_result.append({
        'question': q['short_name'],
        'answers': pretty_question,
        # seats left open because of a tie for the last one(s)
        'unfilled_seats': (q['max'] or 1) - len(winners) if tied else 0,
      })

    return prettified_result


class ElectionLog(models.Model):
  """
  a log of events for an election
  """

  FROZEN = "frozen"
  VOTER_FILE_ADDED = "voter file added"
  DECRYPTIONS_COMBINED = "decryptions combined"
  DELETED = "deleted"
  UNDELETED = "undeleted"

  election = models.ForeignKey(Election, on_delete=models.CASCADE)
  log = models.CharField(max_length=500)
  at = models.DateTimeField(auto_now_add=True)

  class Meta:
    app_label = 'helios'
    indexes = [
      models.Index(fields=['election', 'at'], name='helios_eleclog_elec_at_idx'),
    ]


class VoterFile(models.Model):
  """
  A model to store files that are lists of voters to be processed
  """
  # path where we store voter upload
  PATH = settings.VOTER_UPLOAD_REL_PATH

  election = models.ForeignKey(Election, on_delete=models.CASCADE)

  # we move to storing the content in the DB
  voter_file = models.FileField(upload_to=PATH, max_length=250,null=True)
  voter_file_content = models.TextField(null=True)

  uploaded_at = models.DateTimeField(auto_now_add=True)
  processing_started_at = models.DateTimeField(auto_now_add=False, null=True)
  processing_finished_at = models.DateTimeField(auto_now_add=False, null=True)
  num_voters = models.IntegerField(null=True)

  class Meta:
    app_label = 'helios'

  def itervoters(self):
    if self.voter_file_content:
      if isinstance(self.voter_file_content, str):
        content = self.voter_file_content
      elif isinstance(self.voter_file_content, bytes):
        content = self.voter_file_content.decode('utf-8')
      else:
        raise TypeError("voter_file_content is of type {0} instead of str or bytes"
                        .format(str(type(self.voter_file_content))))

      # now we have to handle non-universal-newline stuff
      # we do this in a simple way: replace all \r with \n
      # then, replace all double \n with single \n
      # this should leave us with only \n
      # We then split the contents by line
      content = content.replace('\r', '\n').replace('\n\n', '\n').split('\n')

      # Excel's "Unicode Text" export is tab-separated: use tabs if the first
      # line starts with a voter type followed by a tab
      first_line = next((line for line in content if line.strip()), '')
      delimiter = '\t' if first_line.split('\t')[0].strip() in AUTH_SYSTEMS else ','
    else:
      content = open(self.voter_file.path, encoding='utf-8', newline='')
      delimiter = ','

    reader = csv.reader(content, delimiter=delimiter)

    for voter_fields in reader:
      # bad line
      if len(voter_fields) < 2:
        continue

      voter_type = voter_fields[0].strip()
      voter_id = voter_fields[1].strip()

      if not voter_type in AUTH_SYSTEMS:
        raise Exception("invalid voter type '%s' for voter id '%s', available voter types are %s" % (voter_type, voter_id, ",".join(AUTH_SYSTEMS.keys())))

      # default to having email be the same as voter_id
      voter_email = voter_id
      if len(voter_fields) > 2:
        # but if it's supplied, it will be the 3rd field.
        voter_email = voter_fields[2].strip()
      if voter_type == "password" and not validate_email(voter_email):
        raise Exception("invalid voter email '%s' for voter id '%s'" % (voter_email, voter_id))

      # same thing for voter display name.
      voter_name = voter_email
      if len(voter_fields) > 3:
        # which is supplied as the 4th field if known.
        voter_name = voter_fields[3].strip()

      yield {
        'voter_type': voter_type,
        'voter_id': voter_id,
        'email': voter_email,
        'name': voter_name,
      }

  def process(self):
    self.processing_started_at = datetime.datetime.utcnow()
    self.save()

    voters = list(self.itervoters())
    self.num_voters = len(voters)
    random.shuffle(voters)

    opted_out_voters = []
    successful_voters = 0

    for voter in voters:
      # Check if email is opted out before processing
      voter_email = voter['email']
      if voter_email and EmailOptOut.is_opted_out(voter_email):
          opted_out_voters.append({
              'email': voter_email,
              'name': voter['name'],
              'voter_id': voter['voter_id'],
              'voter_type': voter['voter_type']
          })
          continue

      if voter['voter_type'] == 'password':
          # does voter for this user already exist
          existing_voter = Voter.get_by_election_and_voter_id(self.election, voter['voter_id'])
          if existing_voter:
              continue
          # create the voter
          voter_uuid = str(uuid.uuid4())
          new_voter = Voter(uuid=voter_uuid, user = None, voter_login_id = voter['voter_id'],
              voter_name = voter['name'], voter_email = voter['email'], election = self.election)
          new_voter.generate_password()
          election=self.election
          if election.use_voter_aliases:
              # Use transaction to ensure alias assignment is atomic
              with transaction.atomic():
                  utils.lock_row(Election, election.id)
                  alias_num = election.last_alias_num + 1
                  new_voter.alias = "V%s" % alias_num
                  new_voter.save()
          else:
              new_voter.save()
          successful_voters += 1
      else:
          # match existing users the same way login does (case-insensitive for e.g. GitHub),
          # so an upload never creates a case-only duplicate of an existing user
          try:
            user = User.get_by_type_and_id(voter['voter_type'], voter['voter_id'])
          except User.DoesNotExist:
            user, _ = User.objects.get_or_create(user_type=voter['voter_type'], user_id=voter['voter_id'], defaults = {'name': voter['voter_id'], 'info': {}, 'token': None})
          existing_voter = Voter.get_by_election_and_user(self.election, user)
          if not existing_voter:
              Voter.register_user_in_election(user, self.election)
              successful_voters += 1

    # Notify admin if there were opted-out voters
    if opted_out_voters:
        from . import tasks
        tasks.notify_admin_opted_out_voters.enqueue(self.election.id, opted_out_voters)

    # report the voters actually added: rows for voters already on the list, or
    # who opted out of Helios emails, are skipped and shouldn't be counted as loaded
    self.num_voters = successful_voters
    self.num_skipped = len(voters) - successful_voters
    self.processing_finished_at = datetime.datetime.utcnow()
    self.save()

    return successful_voters

class Voter(HeliosModel):
  election = models.ForeignKey(Election, on_delete=models.CASCADE)

  # let's link directly to the user now
  # FIXME: delete this as soon as migrations are set up
  #name = models.CharField(max_length = 200, null=True)
  #voter_type = models.CharField(max_length = 100)
  #voter_id = models.CharField(max_length = 100)

  uuid = models.CharField(max_length=50, db_index=True)

  # for users of type password, no user object is created
  # but a dynamic user object is created automatically
  user = models.ForeignKey('helios_auth.User', null=True, on_delete=models.CASCADE)

  # if user is null, then you need a voter login ID and password
  voter_login_id = models.CharField(max_length = 100, null=True)
  voter_password = models.CharField(max_length = 100, null=True)
  voter_name = models.CharField(max_length = 200, null=True)
  voter_email = models.CharField(max_length = 250, null=True)

  # if election uses aliases
  alias = models.CharField(max_length = 100, null=True)

  # we keep a copy here for easy tallying
  vote = LDObjectField(type_hint = 'legacy/EncryptedVote', dynamic_type = True, null=True)
  vote_hash = models.CharField(max_length = 100, null=True)
  cast_at = models.DateTimeField(auto_now_add=False, null=True)

  class Meta:
    unique_together = (('election', 'voter_login_id'))
    app_label = 'helios'

  def __init__(self, *args, **kwargs):
    super(Voter, self).__init__(*args, **kwargs)

  def get_user(self):
    # stub the user so code is not full of IF statements
    return self.user or User(user_type='password', user_id=self.voter_email, name=self.voter_name, info={})

  @classmethod
  @transaction.atomic
  def register_user_in_election(cls, user, election):
    # Check if user email is opted out
    user_email = user.user_id if user else None
    if user_email and EmailOptOut.is_opted_out(user_email):
        raise ValueError(f"Cannot register user {user_email} - email has opted out of Helios emails")

    voter_uuid = str(uuid.uuid4())
    voter = Voter(uuid= voter_uuid, user = user, election = election)

    # Set voter_login_id and voter_email from user object for consistent lookups
    if user:
        voter.voter_login_id = user.user_id
        voter.voter_email = user.info.get('email') or user.user_id

    # do we need to generate an alias?
    if election.use_voter_aliases:
      utils.lock_row(Election, election.id)
      alias_num = election.last_alias_num + 1
      voter.alias = "V%s" % alias_num

    voter.save()
    return voter

  @classmethod
  def get_by_election(cls, election, cast=None, order_by='voter_login_id', after=None, limit=None):
    """
    FIXME: review this for non-GAE?
    """
    query = cls.objects.select_related('election', 'user').filter(election = election)

    # the boolean check is not stupid, this is ternary logic
    # none means don't care if it's cast or not
    if cast is True:
      query = query.exclude(cast_at = None)
    elif cast is False:
      query = query.filter(cast_at = None)

    # little trick to get around GAE limitation
    # order by uuid only when no inequality has been added
    if cast is None or order_by == 'cast_at' or order_by == '-cast_at':
      query = query.order_by(order_by)

      # if we want the list after a certain UUID, add the inequality here
      if after:
        if order_by[0] == '-':
          field_name = "%s__gt" % order_by[1:]
        else:
          field_name = "%s__gt" % order_by
        conditions = {field_name : after}
        query = query.filter (**conditions)

    if limit:
      query = query[:limit]

    return query

  @classmethod
  def get_all_by_election_in_chunks(cls, election, cast=None, chunk=100):
    return cls.get_by_election(election)

  @classmethod
  def get_by_election_and_voter_id(cls, election, voter_id):
    try:
      return cls.objects.get(election = election, voter_login_id = voter_id)
    except cls.DoesNotExist:
      return None

  @classmethod
  def get_by_election_and_user(cls, election, user):
    try:
      return cls.objects.get(election = election, user = user)
    except cls.DoesNotExist:
      return None

  @classmethod
  def get_by_election_and_uuid(cls, election, uuid):
    query = cls.objects.filter(election = election, uuid = uuid)

    try:
      return query[0]
    except:
      return None

  @classmethod
  def get_by_user(cls, user):
    return cls.objects.select_related().filter(user = user).order_by('-cast_at')

  @property
  def datatype(self):
    return self.election.datatype.replace('Election', 'Voter')

  @property
  def vote_tinyhash(self):
    """
    get the tinyhash of the latest castvote
    """
    if not self.vote_hash:
      return None

    return CastVote.objects.get(vote_hash = self.vote_hash).vote_tinyhash

  @property
  def election_uuid(self):
    return self.election.uuid

  @property
  def name(self):
    return self.get_user().name

  @property
  def voter_id(self):
    return self.get_user().user_id

  @property
  def voter_id_hash(self):
    if self.voter_login_id:
      # for backwards compatibility with v3.0, and since it doesn't matter
      # too much if we hash the email or the unique login ID here.
      value_to_hash = self.voter_login_id
    else:
      value_to_hash = self.voter_id

    try:
      return hash_b64(value_to_hash)
    except:
      try:
        return hash_b64(value_to_hash.encode('latin-1'))
      except:
        return hash_b64(value_to_hash.encode('utf-8'))

  @property
  def voter_type(self):
    return self.get_user().user_type

  @property
  def display_html_big(self):
    return self.get_user().display_html_big

  def send_message(self, subject, body):
    self.get_user().send_message(subject, body)

  def can_update_status(self):
    return self.get_user().can_update_status()

  def generate_password(self, length=10):
    if self.voter_password:
      raise Exception("password already exists")

    self.voter_password = utils.random_string(length, alphabet='abcdefghjkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789')

  def store_vote(self, cast_vote):
    # only store the vote if it's cast later than the current one
    if self.cast_at and cast_vote.cast_at < self.cast_at:
      return

    self.vote = cast_vote.vote
    self.vote_hash = cast_vote.vote_hash
    self.cast_at = cast_vote.cast_at
    self.save()

  def last_cast_vote(self):
    return CastVote(vote = self.vote, vote_hash = self.vote_hash, cast_at = self.cast_at, voter=self)


class CastVote(HeliosModel):
  # the reference to the voter provides the voter_uuid
  voter = models.ForeignKey(Voter, on_delete=models.CASCADE)

  # the actual encrypted vote
  vote = LDObjectField(type_hint = 'legacy/EncryptedVote', dynamic_type = True)

  # cache the hash of the vote
  vote_hash = models.CharField(max_length=100, db_index=True)

  # a tiny version of the hash to enable short URLs
  vote_tinyhash = models.CharField(max_length=50, null=True, unique=True)

  cast_at = models.DateTimeField(auto_now_add=True)

  # some ballots can be quarantined (this is not the same thing as provisional)
  quarantined_p = models.BooleanField(default=False, null=False)
  released_from_quarantine_at = models.DateTimeField(auto_now_add=False, null=True)

  # when is the vote verified?
  verified_at = models.DateTimeField(null=True)
  invalidated_at = models.DateTimeField(null=True)

  # auditing purposes, like too many votes from the same IP, if it isn't expected
  cast_ip = models.GenericIPAddressField(null=True)

  class Meta:
    app_label = 'helios'
    indexes = [
      models.Index(fields=['verified_at', 'invalidated_at'], name='helios_cv_verified_invld_idx'),
      models.Index(fields=['cast_at'], name='helios_cv_cast_at_idx'),
    ]

  @property
  def datatype(self):
    return self.voter.datatype.replace('Voter', 'CastVote')

  @property
  def voter_uuid(self):
    return self.voter.uuid

  @property
  def voter_hash(self):
    return self.voter.hash

  @property
  def is_quarantined(self):
    return self.quarantined_p and not self.released_from_quarantine_at

  def set_tinyhash(self):
    """
    find a tiny version of the hash for a URL slug.
    """
    safe_hash = self.vote_hash.decode() if isinstance(self.vote_hash, bytes) else self.vote_hash
    for c in ['/', '+', '#']:
      safe_hash = safe_hash.replace(c, '')

    length = 8
    while True:
      vote_tinyhash = safe_hash[:length]
      if CastVote.objects.filter(vote_tinyhash = vote_tinyhash).count() == 0:
        break
      length += 1

    self.vote_tinyhash = vote_tinyhash

  def save(self, *args, **kwargs):
    """
    override this just to get a hook
    """
    # not saved yet? then we generate a tiny hash
    if not self.vote_tinyhash:
      self.set_tinyhash()

    super(CastVote, self).save(*args, **kwargs)

  @classmethod
  def get_by_voter(cls, voter):
    return cls.objects.select_related('voter', 'voter__election', 'voter__user').filter(voter = voter).order_by('-cast_at')

  def verify_and_store(self):
    # if it's quarantined, don't let this go through
    if self.is_quarantined:
      raise Exception("cast vote is quarantined, verification and storage is delayed.")

    result = self.vote.verify(self.voter.election)

    if result:
      self.verified_at = datetime.datetime.utcnow()
    else:
      self.invalidated_at = datetime.datetime.utcnow()

    # save and store the vote as the voter's last cast vote
    self.save()

    if result:
      self.voter.store_vote(self)

    return result

  def issues(self, election):
    """
    Look for consistency problems
    """
    issues = []

    # check the election
    if self.vote.election_uuid != election.uuid:
      issues.append("the vote's election UUID does not match the election for which this vote is being cast")

    return issues

class AuditedBallot(models.Model):
  """
  ballots for auditing
  """
  election = models.ForeignKey(Election, on_delete=models.CASCADE)
  raw_vote = models.TextField()
  vote_hash = models.CharField(max_length=100)
  added_at = models.DateTimeField(auto_now_add=True)

  class Meta:
    app_label = 'helios'
    indexes = [
      models.Index(fields=['election', 'vote_hash'], name='helios_ab_elec_hash_idx'),
    ]

  @classmethod
  def get(cls, election, vote_hash):
    return cls.objects.get(election = election, vote_hash = vote_hash)

  @classmethod
  def get_by_election(cls, election, after=None, limit=None):
    query = cls.objects.filter(election = election).order_by('vote_hash')

    # if we want the list after a certain UUID, add the inequality here
    if after:
      query = query.filter(vote_hash__gt = after)

    if limit:
      query = query[:limit]

    return query


class Trustee(HeliosModel):
  election = models.ForeignKey(Election, on_delete=models.CASCADE)

  uuid = models.CharField(max_length=50, db_index=True)
  name = models.CharField(max_length=200)
  email = models.EmailField()
  secret = models.CharField(max_length=100)

  # public key
  public_key = LDObjectField(type_hint = 'legacy/EGPublicKey',
                             dynamic_type = True,
                             null=True)
  public_key_hash = models.CharField(max_length=100)

  # secret key
  # if the secret key is present, this means
  # Helios is playing the role of the trustee.
  secret_key = LDObjectField(type_hint = 'legacy/EGSecretKey',
                             dynamic_type = True,
                             null=True)

  # proof of knowledge of secret key
  pok = LDObjectField(type_hint = 'legacy/DLogProof',
                      dynamic_type = True,
                      null=True)

  # decryption factors
  decryption_factors = LDObjectField(type_hint = datatypes.arrayOf(datatypes.arrayOf('core/BigInteger')),
                                     dynamic_type = True,
                                     null=True)

  decryption_proofs = LDObjectField(type_hint = datatypes.arrayOf(datatypes.arrayOf('legacy/EGZKProof')),
                                    dynamic_type = True,
                                    null=True)

  class Meta:
    unique_together = (('election', 'email'))
    app_label = 'helios'

  def save(self, *args, **kwargs):
    """
    override this just to get a hook
    """
    # not saved yet?
    if not self.secret:
      self.secret = utils.random_string(12)
      self.election.append_log("Trustee %s added" % self.name)

    super(Trustee, self).save(*args, **kwargs)

  @classmethod
  def get_by_election(cls, election):
    return cls.objects.select_related('election').filter(election = election)

  @classmethod
  def get_by_uuid(cls, uuid):
    return cls.objects.get(uuid = uuid)

  @classmethod
  def get_by_election_and_uuid(cls, election, uuid):
    return cls.objects.get(election = election, uuid = uuid)

  @classmethod
  def get_by_election_and_email(cls, election, email):
    try:
      return cls.objects.get(election = election, email = email)
    except cls.DoesNotExist:
      return None

  @property
  def datatype(self):
    return self.election.datatype.replace('Election', 'Trustee')

  def verify_decryption_proofs(self):
    """
    verify that the decryption proofs match the tally for the election
    """
    if self.election.is_ec:
      return self.election.encrypted_tally.verify_decryption_proofs(
        self.decryption_factors, self.decryption_proofs, self.public_key,
        election_hash=self.election.compute_hash()
      )
    # verify_decryption_proofs(self, decryption_factors, decryption_proofs, public_key, challenge_generator):
    return self.election.encrypted_tally.verify_decryption_proofs(self.decryption_factors, self.decryption_proofs, self.public_key, algs.EG_fiatshamir_challenge_generator)


class EmailOptOut(models.Model):
  email_hash = models.CharField(max_length=64, unique=True, help_text="SHA-256 hash of lowercase email")
  opted_out_at = models.DateTimeField(auto_now_add=True)
  user_agent = models.CharField(max_length=500, null=True, blank=True, help_text="User agent when opt-out was requested")
  ip_address = models.GenericIPAddressField(null=True, blank=True, help_text="IP address when opt-out was requested")
  
  class Meta:
    app_label = 'helios'
    
  def __str__(self):
    return f"EmailOptOut {self.email_hash[:8]}... at {self.opted_out_at}"
    
  @classmethod
  def is_opted_out(cls, email):
    if not email:
      return False
      
    email_hash = utils.hash_email(email)
    if not email_hash:
      return False
      
    return cls.objects.filter(email_hash=email_hash).exists()
    
  @classmethod  
  def add_opt_out(cls, email, user_agent=None, ip_address=None):
    if not email:
      return None
      
    email_hash = utils.hash_email(email)
    if not email_hash:
      return None
      
    opt_out, created = cls.objects.get_or_create(
      email_hash=email_hash,
      defaults={
        'user_agent': user_agent,
        'ip_address': ip_address
      }
    )
    
    return opt_out
    
  @classmethod
  def remove_opt_out(cls, email):
    if not email:
      return False
      
    email_hash = utils.hash_email(email)
    if not email_hash:
      return False
      
    deleted_count, _ = cls.objects.filter(email_hash=email_hash).delete()
    return deleted_count > 0


class SiteAnnouncement(models.Model):
  """A single banner message shown on every page, set from the site admin page."""
  text = models.TextField(blank=True)
  updated_at = models.DateTimeField(auto_now=True)

  class Meta:
    app_label = 'helios'

  @classmethod
  def current_text(cls):
    announcement = cls.objects.filter(pk=1).first()
    return announcement.text if announcement else ''

  @classmethod
  def set_text(cls, text):
    cls.objects.update_or_create(pk=1, defaults={'text': text})
