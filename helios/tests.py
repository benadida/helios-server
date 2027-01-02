"""
Unit Tests for Helios
"""

import datetime
import logging
import random as stdlib_random
import re
import uuid
from io import StringIO
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

import django_webtest
from django.conf import settings
from django.core import mail
from django.core.files import File
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from django.utils.html import escape as html_escape
from django_tasks import TaskResultStatus
from django_tasks_db.management.commands.db_worker import Worker
from django_tasks_db.models import DBTaskResult

import helios.datatypes as datatypes
import helios.models as models
import helios.utils as utils
import helios.views as views
from helios import tasks
from helios.crypto import algs, electionalgs
from helios.crypto import elgamal as crypto_elgamal
from helios.crypto import utils as crypto_utils
from helios.workflows import homomorphic
from helios_auth import models as auth_models


def run_queued_tasks():
    """run every queued background task, as `manage.py db_worker --batch` would, and fail on any task error"""
    worker = Worker(queue_names=['*'], excluded_queue_names=[], interval=0, batch=True, backend_name='default',
                    startup_delay=False, max_tasks=None, worker_id='test-worker')
    # the worker closes connections that are in a transaction, which would end the test's transaction
    with mock.patch('django_tasks_db.management.commands.db_worker.close_old_connections'):
        worker.run()
    failed = DBTaskResult.objects.failed()
    assert not failed.exists(), [(t.task_path, t.traceback) for t in failed]


class RandomMpzLtTests(TestCase):
    """
    Tests for helios.crypto.utils.random_mpz_lt, which must sample uniformly
    from [0, maximum) -- every exponent in the system is drawn through it.
    """

    # the exponent modulus every real draw is bounded by
    Q = views.ELGAMAL_PARAMS.q

    class ScriptedRandom(object):
        """
        Replays a canned sequence of draws and records the bit counts asked for.

        getrandbits is honest about its width -- each value is masked to the
        number of bits requested, exactly as a real generator would -- so a test
        can tell a 255-bit draw from a 256-bit one by what comes back. Running
        the sequence dry raises rather than blocking, so a regression that stops
        the rejection loop from terminating fails the test instead of hanging it.
        """

        def __init__(self, values):
            self.values = list(values)
            self.requested_bits = []

        def getrandbits(self, n_bits):
            self.requested_bits.append(n_bits)
            if not self.values:
                raise AssertionError(
                    "random_mpz_lt drew more times than the test scripted; "
                    "the rejection loop is not terminating")
            return self.values.pop(0) & ((1 << n_bits) - 1)

    def test_samples_the_top_of_the_range(self):
        """
        Regression test: sizing the draw with floor(log2(q)) asked for one bit
        too few and capped the output below 2^(bit_length - 1), so the top 5.6%
        of [0, q) was never sampled. That made the simulated branch of a
        disjunctive proof distinguishable from the real one, which leaks the
        plaintext.

        q - 1 lies in that top slice, so it survives a full-width draw but loses
        its high bit to a one-bit-short one -- enough to tell the two sizings
        apart without any real randomness.
        """
        n_bits = self.Q.bit_length()
        top_slice = 1 << (n_bits - 1)
        # q is prime, hence not a power of two, so q - 1 is inside the slice
        self.assertGreater(self.Q - 1, top_slice)

        scripted = self.ScriptedRandom([self.Q - 1])
        result = crypto_utils.random_mpz_lt(self.Q, strong_random=scripted)
        self.assertEqual(scripted.requested_bits, [n_bits])
        self.assertEqual(result, self.Q - 1)
        self.assertGreaterEqual(result, top_slice)

    def test_redraws_values_at_or_above_maximum(self):
        """Draws >= maximum are discarded and redrawn, keeping the result in range."""
        n_bits = self.Q.bit_length()
        scripted = self.ScriptedRandom([self.Q, self.Q + 1, self.Q - 1])
        result = crypto_utils.random_mpz_lt(self.Q, strong_random=scripted)
        self.assertEqual(result, self.Q - 1)
        self.assertEqual(scripted.requested_bits, [n_bits] * 3)

    def test_rejects_non_positive_maximum(self):
        """
        No integer satisfies 0 <= res < maximum when maximum <= 0, so the
        rejection loop would spin forever. Fail loudly instead, as the previous
        math.log implementation did.
        """
        for maximum in (0, -1, -self.Q):
            with self.subTest(maximum=maximum):
                # a scripted generator turns a regression here into a failure
                # rather than a hang
                scripted = self.ScriptedRandom([0, 0, 0])
                with self.assertRaises(ValueError):
                    crypto_utils.random_mpz_lt(maximum, strong_random=scripted)
                self.assertEqual(scripted.requested_bits, [])


class ElectionModelTests(TestCase):
    fixtures = ['users.json']
    allow_database_queries = True

    def create_election(self):
        return models.Election.get_or_create(
            short_name='demo',
            name='Demo Election',
            description='Demo Election Description',
            admin=self.user)

    def setup_questions(self):
        QUESTIONS = [{"answer_urls": [None, None, None], "answers": ["a", "b", "c"], "choice_type": "approval", "max": 1, "min": 0, "question": "w?", "result_type": "absolute", "short_name": "w?", "tally_type": "homomorphic"}]
        self.election.questions = QUESTIONS

    def setup_trustee(self):
        self.election.generate_trustee(views.ELGAMAL_PARAMS)

    def setup_openreg(self):
        self.election.openreg=True
        self.election.save()
    
    def setUp(self):
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.fb_user = auth_models.User.objects.filter(user_type='facebook')[0]
        self.election, self.created_p = self.create_election()

    def test_create_election(self):
        # election should be created
        self.assertTrue(self.created_p)

        # should have a creation time
        self.assertNotEqual(self.election.created_at, None)
        self.assertTrue(self.election.created_at < datetime.datetime.utcnow())

    def test_description_bleached(self):
        self.election.description = (
            '<h2>Board</h2><p onclick="x()">Read <a href="https://example.org" title="t" target="_blank">this</a>'
            ' <a href="javascript:alert(1)">bad</a></p><!-- note --><script>alert(1)</script><img src=x onerror=y>'
            '<table><tr><td>cell</td></tr></table>')
        self.assertEqual(
            self.election.description_bleached,
            '<h2>Board</h2><p>Read <a href="https://example.org" title="t">this</a> <a>bad</a></p>cell')

    def test_pretty_eligibility_escapes_group_name(self):
        self.election.eligibility = [{'auth_system': 'facebook', 'constraint': [{'group': {'id': '1', 'name': '<b>Group</b>'}}]}]
        self.assertIn('&lt;b&gt;Group&lt;/b&gt;', self.election.pretty_eligibility)
        self.assertNotIn('<b>', self.election.pretty_eligibility)

    def test_find_election(self):
        election = models.Election.get_by_user_as_admin(self.user)[0]
        self.assertEqual(self.election, election)

        election = models.Election.get_by_uuid(self.election.uuid)
        self.assertEqual(self.election, election)

        election = models.Election.get_by_short_name(self.election.short_name)
        self.assertEqual(self.election, election)
        
    def test_setup_trustee(self):
        self.setup_trustee()
        self.assertEqual(self.election.num_trustees, 1)

    def test_add_voters_file(self):
        election = self.election

        FILE = "helios/fixtures/voter-file.csv"
        with open(FILE, 'r', encoding='utf-8') as f:
            vf = models.VoterFile.objects.create(election = election, voter_file = File(f, "voter_file.css"))
            vf.process()

        # make sure that we stripped things correctly
        voter = election.voter_set.get(voter_login_id = 'benadida5')
        self.assertEqual(voter.voter_email, 'ben5@adida.net')
        self.assertEqual(voter.voter_name, 'Ben5 Adida')

    def test_add_voters_file_github_case_insensitive(self):
        # an existing GitHub user with different casing must be reused, not duplicated (#506)
        existing = auth_models.User.objects.create(user_type='github', user_id='Alice', name='Alice', info={})

        vf = models.VoterFile.objects.create(election=self.election, voter_file_content='github,alice\n')
        vf.process()

        self.assertEqual(auth_models.User.objects.filter(user_type='github', user_id__iexact='alice').count(), 1)
        self.assertEqual(auth_models.User.get_by_type_and_id('github', 'Alice').id, existing.id)
        self.assertEqual(self.election.voter_set.get(user=existing).voter_login_id, 'Alice')

    def test_add_voters_file_counts_only_added_voters(self):
        # a duplicate row and an opted-out voter are skipped, so they must not be
        # reported as loaded
        models.EmailOptOut.add_opt_out('optedout@example.com')
        content = ("password,v1,v1@example.com,Voter One\n"
                   "password,v1,v1@example.com,Voter One\n"
                   "password,v2,optedout@example.com,Voter Two\n"
                   "password,v3,v3@example.com,Voter Three\n")
        vf = models.VoterFile.objects.create(election=self.election, voter_file_content=content)
        added = vf.process()

        self.assertEqual(added, 2)
        self.assertEqual(models.VoterFile.objects.get(id=vf.id).num_voters, 2)
        self.assertEqual(vf.num_skipped, 2)

    def test_voters_file_google_id_must_be_email(self):
        # a Google voter whose ID isn't an email address can't log in or be emailed
        for voter_id in ['someuser', '<someuser>', '']:
            with self.subTest(voter_id=voter_id):
                vf = models.VoterFile(election=self.election, voter_file_content='google,%s\n' % voter_id)
                with self.assertRaisesMessage(Exception, "invalid Google voter id '%s'" % voter_id):
                    list(vf.itervoters())

        vf = models.VoterFile(election=self.election, voter_file_content='google, some.user+vote@example.com\ngithub,someuser\n')
        self.assertEqual([v['voter_id'] for v in vf.itervoters()], ['some.user+vote@example.com', 'someuser'])

    def test_voter_file_process_task_skips_processed_file(self):
        # a requeued task must not reprocess the file and reset its counts to zero
        vf = models.VoterFile.objects.create(election=self.election, voter_file_content='password,v1,v1@example.com,Voter One\n')
        for _ in range(2):
            tasks.voter_file_process.enqueue(vf.id)
            run_queued_tasks()
        self.assertEqual(models.VoterFile.objects.get(id=vf.id).num_voters, 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_check_issues_before_freeze(self):
        # should be three issues: no trustees, and no questions, and no voters
        issues = self.election.issues_before_freeze
        self.assertEqual(len(issues), 3)

        self.setup_questions()

        # should be two issues: no trustees, and no voters
        issues = self.election.issues_before_freeze
        self.assertEqual(len(issues), 2)

        self.election.questions = None

        self.setup_trustee()

        # should be two issues: no questions, and no voters
        issues = self.election.issues_before_freeze
        self.assertEqual(len(issues), 2)
        
        self.setup_questions()

        # move to open reg
        self.setup_openreg()

        issues = self.election.issues_before_freeze
        self.assertEqual(len(issues), 0)
        
    def test_helios_trustee(self):
        self.election.generate_trustee(views.ELGAMAL_PARAMS)

        self.assertTrue(self.election.has_helios_trustee())

        trustee = self.election.get_helios_trustee()
        self.assertNotEqual(trustee, None)

    def test_log(self):
        LOGS = ["testing 1", "testing 2", "testing 3"]

        for l in LOGS:
            self.election.append_log(l)

        pulled_logs = [l.log for l in self.election.get_log().all()]
        pulled_logs.reverse()

        self.assertEqual(LOGS,pulled_logs)

    def test_eligibility(self):
        self.election.eligibility = [{'auth_system': self.user.user_type}]

        # without openreg, this should be false
        self.assertFalse(self.election.user_eligible_p(self.user))
        
        # what about after saving?
        self.election.save()
        e = models.Election.objects.get(uuid = self.election.uuid)
        self.assertEqual(e.eligibility, [{'auth_system': self.user.user_type}])

        self.election.openreg = True

        # without openreg, and now true
        self.assertTrue(self.election.user_eligible_p(self.user))

        # try getting pretty eligibility, make sure it doesn't throw an exception
        assert self.user.user_type in self.election.pretty_eligibility

    def test_facebook_eligibility(self):
        self.election.eligibility = [{'auth_system': 'facebook', 'constraint':[{'group': {'id': '123', 'name':'Fake Group'}}]}]

        import settings
        fb_enabled = 'facebook' in settings.AUTH_ENABLED_SYSTEMS
        if not fb_enabled:
            logging.error("'facebook' not enabled for auth, cannot its constraints.")
            self.assertFalse(self.election.user_eligible_p(self.fb_user))
            return

        # without openreg, this should be false
        self.assertFalse(self.election.user_eligible_p(self.fb_user))
        
        self.election.openreg = True

        # fake out the facebook constraint checking, since
        # our access_token is obviously wrong
        from helios_auth.auth_systems import facebook

        def fake_check_constraint(constraint, user):
            return constraint == {'group': {'id': '123', 'name':'Fake Group'}} and user == self.fb_user                
        facebook.check_constraint = fake_check_constraint

        self.assertTrue(self.election.user_eligible_p(self.fb_user))

        # also check that eligibility_category_id does the right thing
        self.assertEqual(self.election.eligibility_category_id('facebook'), '123')

    def test_freeze(self):
        # freezing without trustees and questions, no good
        def try_freeze():
            self.election.freeze()
        self.assertRaises(Exception, try_freeze)
        
        self.setup_questions()
        self.setup_trustee()
        self.setup_openreg()

        # this time it should work
        try_freeze()
        
        # make sure it logged something
        self.assertTrue(len(self.election.get_log().all()) > 0)

    def test_archive(self):
        self.election.archived_at = datetime.datetime.utcnow()
        self.assertTrue(self.election.is_archived)

        self.election.archived_at = None
        self.assertFalse(self.election.is_archived)

    def test_soft_delete(self):
        # Test that soft delete sets the flags correctly
        self.assertFalse(self.election.is_deleted)
        self.assertIsNone(self.election.deleted_at)

        # Soft delete the election
        self.election.soft_delete()
        self.assertTrue(self.election.is_deleted)
        self.assertIsNotNone(self.election.deleted_at)

        # Verify it's logged
        log_entries = self.election.get_log().all()
        self.assertTrue(any('deleted' in log.log.lower() for log in log_entries))

        # Test that deleted elections are excluded from default queries
        elections = models.Election.objects.filter(uuid=self.election.uuid)
        self.assertEqual(len(elections), 0)

        # But can still be found with objects_with_deleted
        election = models.Election.objects_with_deleted.get(uuid=self.election.uuid)
        self.assertEqual(election, self.election)

        # Test that get_by_uuid respects the default manager (excludes deleted)
        election = models.Election.get_by_uuid(self.election.uuid)
        self.assertIsNone(election)

        # But get_by_uuid with include_deleted=True should work
        election = models.Election.get_by_uuid(self.election.uuid, include_deleted=True)
        self.assertEqual(election, self.election)

        # Test undelete
        self.election.undelete()
        self.assertFalse(self.election.is_deleted)
        self.assertIsNone(self.election.deleted_at)

        # Should be visible in default queries again
        elections = models.Election.objects.filter(uuid=self.election.uuid)
        self.assertEqual(len(elections), 1)

    def test_voter_registration(self):
        # before adding a voter
        voters = models.Voter.get_by_election(self.election)
        self.assertEqual(0, len(voters))

        # make sure no voter yet
        voter = models.Voter.get_by_election_and_user(self.election, self.user)
        self.assertIsNone(voter)

        # make sure no voter at all across all elections
        voters = models.Voter.get_by_user(self.user)
        self.assertEqual(0, len(voters))

        # register the voter
        voter = models.Voter.register_user_in_election(self.user, self.election)
        
        # make sure voter is there now
        voter_2 = models.Voter.get_by_election_and_user(self.election, self.user)

        self.assertIsNotNone(voter)
        self.assertIsNotNone(voter_2)
        self.assertEqual(voter, voter_2)

        # make sure voter is there in this call too
        voters = models.Voter.get_by_user(self.user)
        self.assertEqual(1, len(voters))
        self.assertEqual(voter, voters[0])

        voter_2 = models.Voter.get_by_election_and_uuid(self.election, voter.uuid)
        self.assertEqual(voter, voter_2)

        self.assertEqual(voter.user, self.user)


class AbsoluteWinnerCalculationTests(TestCase):
    """
    Tests for the one_question_winner method with absolute result type.

    These tests verify that integer division is used correctly when calculating
    the majority threshold. With 5 votes, a candidate needs 3 votes to win
    (5//2 + 1 = 3). With 6 votes, a candidate needs 4 votes (6//2 + 1 = 4).

    Regression tests for GitHub issue #417.
    """

    def make_absolute_question(self):
        """Create a question with absolute result type"""
        return {
            "answer_urls": [None, None],
            "answers": ["Yes", "No"],
            "choice_type": "approval",
            "max": 1,
            "min": 0,
            "question": "Test?",
            "result_type": "absolute",
            "short_name": "Test?",
            "tally_type": "homomorphic"
        }

    def test_absolute_winner_with_5_votes_needs_3_to_win(self):
        """
        With 5 total votes, a candidate needs 3 votes to win (5//2 + 1 = 3).

        This tests the integer division fix: with float division (5/2 + 1 = 3.5),
        a candidate with 3 votes would incorrectly not win.
        """
        question = self.make_absolute_question()
        # Result: Yes got 3 votes, No got 2 votes
        result = [3, 2]
        num_cast_votes = 5

        winners = models.Election.one_question_winner(question, result, num_cast_votes)

        # Candidate 0 (Yes) should win with 3 votes (absolute majority of 5)
        self.assertEqual(winners, [0])

    def test_absolute_winner_with_5_votes_2_not_enough(self):
        """
        With 5 total votes, 2 votes is not enough to win (needs 3).
        """
        question = self.make_absolute_question()
        # Result: Yes got 2 votes, No got 3 votes (but No needs 3 to win too)
        result = [2, 3]
        num_cast_votes = 5

        winners = models.Election.one_question_winner(question, result, num_cast_votes)

        # Candidate 1 (No) wins with 3 votes
        self.assertEqual(winners, [1])

    def test_absolute_no_winner_with_5_votes_when_tie(self):
        """
        With 5 votes split without anyone reaching majority, no winner.
        """
        question = self.make_absolute_question()
        # Result: Yes got 2 votes, No got 2 votes, 1 abstention
        result = [2, 2]
        num_cast_votes = 5

        winners = models.Election.one_question_winner(question, result, num_cast_votes)

        # No one has 3 votes, so no winner
        self.assertEqual(winners, [])

    def test_absolute_winner_with_6_votes_needs_4_to_win(self):
        """
        With 6 total votes, a candidate needs 4 votes to win (6//2 + 1 = 4).
        """
        question = self.make_absolute_question()
        # Result: Yes got 4 votes, No got 2 votes
        result = [4, 2]
        num_cast_votes = 6

        winners = models.Election.one_question_winner(question, result, num_cast_votes)

        # Candidate 0 (Yes) should win with 4 votes
        self.assertEqual(winners, [0])

    def test_absolute_no_winner_with_6_votes_only_3(self):
        """
        With 6 total votes, 3 votes is not enough to win (needs 4).
        """
        question = self.make_absolute_question()
        # Result: Yes got 3 votes, No got 3 votes
        result = [3, 3]
        num_cast_votes = 6

        winners = models.Election.one_question_winner(question, result, num_cast_votes)

        # Neither candidate has 4 votes, so no winner
        self.assertEqual(winners, [])

    def test_absolute_winner_with_7_votes_needs_4_to_win(self):
        """
        With 7 total votes, a candidate needs 4 votes to win (7//2 + 1 = 4).
        """
        question = self.make_absolute_question()
        # Result: Yes got 4 votes, No got 3 votes
        result = [4, 3]
        num_cast_votes = 7

        winners = models.Election.one_question_winner(question, result, num_cast_votes)

        # Candidate 0 (Yes) should win with 4 votes
        self.assertEqual(winners, [0])

    def test_relative_winner_does_not_require_majority(self):
        """
        With relative result type, highest vote count wins regardless of majority.
        """
        question = self.make_absolute_question()
        question['result_type'] = 'relative'
        # Result: Yes got 2 votes, No got 1 vote
        result = [2, 1]
        num_cast_votes = 5

        winners = models.Election.one_question_winner(question, result, num_cast_votes)

        # Candidate 0 (Yes) wins even without majority in relative mode
        self.assertEqual(winners, [0])


class ElectionAlgsWinnerCalculationTests(TestCase):
    """
    Tests for the one_question_winner function in helios.crypto.electionalgs.

    This is a duplicate of the function in models.py and needs the same
    integer division fix. These tests verify both implementations are correct.

    Regression tests for GitHub issue #417.
    """

    def make_absolute_question(self):
        """Create a question with absolute result type"""
        return {
            "answer_urls": [None, None],
            "answers": ["Yes", "No"],
            "choice_type": "approval",
            "max": 1,
            "min": 0,
            "question": "Test?",
            "result_type": "absolute",
            "short_name": "Test?",
            "tally_type": "homomorphic"
        }

    def test_electionalgs_absolute_winner_with_5_votes_needs_3_to_win(self):
        """
        With 5 total votes, a candidate needs 3 votes to win (5//2 + 1 = 3).
        Tests the electionalgs.one_question_winner function.
        """
        question = self.make_absolute_question()
        result = [3, 2]
        num_cast_votes = 5

        winners = electionalgs.one_question_winner(question, result, num_cast_votes)

        self.assertEqual(winners, [0])

    def test_electionalgs_absolute_winner_with_7_votes_needs_4_to_win(self):
        """
        With 7 total votes, a candidate needs 4 votes to win (7//2 + 1 = 4).
        Tests the electionalgs.one_question_winner function.
        """
        question = self.make_absolute_question()
        result = [4, 3]
        num_cast_votes = 7

        winners = electionalgs.one_question_winner(question, result, num_cast_votes)

        self.assertEqual(winners, [0])

    def test_electionalgs_absolute_no_winner_when_threshold_not_met(self):
        """
        With 5 votes, 2 votes is not enough to win.
        Tests the electionalgs.one_question_winner function.
        """
        question = self.make_absolute_question()
        result = [2, 2]
        num_cast_votes = 5

        winners = electionalgs.one_question_winner(question, result, num_cast_votes)

        self.assertEqual(winners, [])


class TieForLastSeatTests(TestCase):
    """
    A tie for a question's last seat leaves the tied seats unfilled instead of
    breaking it by answer order. Regression tests for GitHub issue #491.
    """

    def make_question(self, the_max, result_type='relative', num_answers=5):
        return {
            "answer_urls": [None] * num_answers,
            "answers": ["A", "B", "C", "D", "E"][:num_answers],
            "choice_type": "approval",
            "max": the_max,
            "min": 0,
            "question": "Test?",
            "result_type": result_type,
            "short_name": "Test?",
            "tally_type": "homomorphic"
        }

    def assert_result(self, question, result, num_cast_votes, winners, tied):
        self.assertEqual(
            electionalgs.one_question_result(question, result, num_cast_votes),
            (winners, tied))
        self.assertEqual(
            models.Election.one_question_winner(question, result, num_cast_votes),
            winners)
        self.assertEqual(
            electionalgs.one_question_winner(question, result, num_cast_votes),
            winners)

    def test_tie_for_last_seat_leaves_it_unfilled(self):
        # C and D tie for the 3rd seat
        self.assert_result(self.make_question(3), [10, 8, 5, 5, 3], 20, [0, 1], [2, 3])

    def test_tie_does_not_depend_on_answer_order(self):
        self.assert_result(self.make_question(3), [5, 8, 10, 3, 5], 20, [2, 1], [0, 4])

    def test_tie_spanning_several_seats(self):
        # B, C and D tie for the last 2 seats
        self.assert_result(self.make_question(3), [10, 5, 5, 5, 3], 20, [0], [1, 2, 3])

    def test_tie_above_last_seat_is_not_a_tie(self):
        self.assert_result(self.make_question(3), [10, 8, 8, 5, 3], 20, [0, 1, 2], [])

    def test_all_seats_filled_without_tie(self):
        self.assert_result(self.make_question(3), [10, 8, 5, 4, 3], 20, [0, 1, 2], [])

    def test_as_many_seats_as_answers(self):
        self.assert_result(self.make_question(3, num_answers=3), [5, 5, 5], 10, [0, 1, 2], [])

    def test_relative_tie_for_single_seat(self):
        self.assert_result(self.make_question(1, num_answers=2), [4, 4], 8, [], [0, 1])

    def test_relative_single_seat_without_tie(self):
        self.assert_result(self.make_question(1, num_answers=3), [4, 2, 4], 10, [], [0, 2])
        self.assert_result(self.make_question(1, num_answers=3), [4, 2, 5], 11, [2], [])

    def test_no_votes_is_a_tie(self):
        self.assert_result(self.make_question(1, num_answers=2), [0, 0], 0, [], [0, 1])

    def test_absolute_tie_has_no_majority(self):
        # no majority, so no winner; that's not reported as a tie
        self.assert_result(self.make_question(1, 'absolute', 2), [3, 3], 6, [], [])

    def test_absolute_majority_wins(self):
        self.assert_result(self.make_question(1, 'absolute', 3), [1, 4, 2], 7, [1], [])

    def test_pretty_result_marks_tie(self):
        election = models.Election(
            questions=[self.make_question(3)],
            result=[[10, 8, 5, 5, 3]])
        with mock.patch.object(models.Election, 'num_cast_votes', 20):
            question = election.pretty_result[0]

        self.assertEqual(question['unfilled_seats'], 1)
        self.assertEqual(
            [(a['answer'], a['winner'], a['tied']) for a in question['answers']],
            [('A', True, False), ('B', True, False), ('C', False, True),
             ('D', False, True), ('E', False, False)])

    def test_pretty_result_without_tie(self):
        election = models.Election(
            questions=[self.make_question(3)],
            result=[[10, 8, 5, 4, 3]])
        with mock.patch.object(models.Election, 'num_cast_votes', 20):
            question = election.pretty_result[0]

        self.assertEqual(question['unfilled_seats'], 0)
        self.assertEqual(
            [a['winner'] for a in question['answers']],
            [True, True, True, False, False])
        self.assertFalse(any(a['tied'] for a in question['answers']))


class VoterModelTests(TestCase):
    fixtures = ['users.json', 'election.json']
    allow_database_queries = True

    def setUp(self):
        self.election = models.Election.objects.get(short_name='test')

    def test_create_password_voter(self):
        v = models.Voter(uuid = str(uuid.uuid4()), election = self.election, voter_login_id = 'voter_test_1', voter_name = 'Voter Test 1', voter_email='foobar@acme.com')

        v.generate_password()

        v.save()
        
        # password has been generated!
        self.assertFalse(v.voter_password is None)

        # can't generate passwords twice
        self.assertRaises(Exception, lambda: v.generate_password())
        
        # check that you can get at the voter user structure
        self.assertEqual(v.get_user().user_id, v.voter_email)


class CastVoteModelTests(TestCase):
    fixtures = ['users.json', 'election.json']
    allow_database_queries = True

    def setUp(self):
        self.election = models.Election.objects.get(short_name='test')
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')

        # register the voter
        self.voter = models.Voter.register_user_in_election(self.user, self.election)

    def test_cast_vote(self):
        pass

class BallotGroupMembershipTests(TestCase):
    """
    A cast ballot's ciphertext elements must lie in the order-q subgroup named by
    the election public key. The Helios parameters use a 2048-bit p with a 256-bit
    q, so p-1 has a large cofactor and elements of small order do exist; the proof
    of knowledge on its own does not confine alpha and beta to the subgroup.

    A cast ballot deserializes into crypto.elgamal by way of datatypes.legacy, so
    that is the implementation exercised here.
    """
    allow_database_queries = False

    # fixed so that a failure reproduces exactly; no assertion depends on the
    # particular values drawn
    SEED = 20260815

    def setUp(self):
        params = views.ELGAMAL_PARAMS
        self.p, self.q, self.g = params.p, params.q, params.g
        self.rand = stdlib_random.Random(self.SEED)

        self.pk = crypto_elgamal.PublicKey()
        self.pk.p, self.pk.q, self.pk.g = self.p, self.q, self.g
        self.pk.y = pow(self.g, self.rand.randrange(2, self.q), self.p)

        self.plaintexts = homomorphic.EncryptedAnswer.generate_plaintexts(self.pk)

        # p-1 has order 2, and is a witness that p is not a safe prime
        self.small_order_element = self.p - 1

    def encrypt(self, exponent, randomness, outside_subgroup=False):
        """
        encrypt g^exponent, optionally pushing alpha out of the order-q subgroup
        """
        ciphertext = crypto_elgamal.Ciphertext()
        ciphertext.pk = self.pk
        ciphertext.alpha = pow(self.g, randomness, self.p)
        if outside_subgroup:
            ciphertext.alpha = (ciphertext.alpha * self.small_order_element) % self.p
        ciphertext.beta = (pow(self.pk.y, randomness, self.p) * pow(self.g, exponent, self.p)) % self.p
        return ciphertext

    def simulate_proof(self, ciphertext, plaintext, challenge):
        """
        the textbook simulation, spelled out so that the whole forgery is driven by
        this test's seeded randomness rather than the process CSPRNG
        """
        proof = crypto_elgamal.ZKProof()
        proof.challenge = challenge
        proof.response = self.rand.randrange(self.q)

        beta_over_m = (ciphertext.beta * pow(plaintext.m, -1, self.p)) % self.p
        proof.commitment = {
            'A': (pow(self.g, proof.response, self.p)
                  * pow(pow(ciphertext.alpha, challenge, self.p), -1, self.p)) % self.p,
            'B': (pow(self.pk.y, proof.response, self.p)
                  * pow(pow(beta_over_m, challenge, self.p), -1, self.p)) % self.p,
        }
        return proof

    def forge_disjunctive_proof(self, ciphertext, real_index, randomness):
        """
        A disjunctive proof for a ciphertext whose alpha carries a factor of order 2.
        Every stored challenge is ground to be even, so that factor raised to the
        challenge is 1 and cancels out of each verification equation. It takes a
        couple of attempts, which is why the subgroup check cannot be left to the
        proof itself.
        """
        for _ in range(100):
            proofs = [
                None if index == real_index else self.simulate_proof(
                    ciphertext, self.plaintexts[index], 2 * self.rand.randrange(1, self.q // 2))
                for index in range(len(self.plaintexts))
            ]

            commitment_randomness = self.rand.randrange(self.q)
            real_proof = crypto_elgamal.ZKProof()
            real_proof.commitment = {
                'A': pow(self.g, commitment_randomness, self.p),
                'B': pow(self.pk.y, commitment_randomness, self.p),
            }
            proofs[real_index] = real_proof

            challenge = (algs.EG_disjunctive_challenge_generator([p.commitment for p in proofs])
                         - sum(p.challenge for i, p in enumerate(proofs) if i != real_index)) % self.q
            if challenge % 2:
                continue

            real_proof.challenge = challenge
            real_proof.response = (commitment_randomness + randomness * challenge) % self.q
            return crypto_elgamal.ZKDisjunctiveProof(proofs)

        self.fail("could not grind an even challenge")

    def build_answer(self, forged):
        """
        a single question, two answers, voting for the first one
        """
        randomness = [self.rand.randrange(self.q) for _ in range(2)]
        choices = [self.encrypt(1, randomness[0], outside_subgroup=forged),
                   self.encrypt(0, randomness[1])]

        if forged:
            prove = self.forge_disjunctive_proof
        else:
            def prove(ciphertext, real_index, r):
                return ciphertext.generate_disjunctive_encryption_proof(
                    self.plaintexts, real_index, r, algs.EG_disjunctive_challenge_generator)

        answer = homomorphic.EncryptedAnswer()
        answer.choices = choices
        answer.individual_proofs = [prove(choices[0], 1, randomness[0]),
                                    prove(choices[1], 0, randomness[1])]
        answer.overall_proof = prove(choices[0] * choices[1], 1,
                                     (randomness[0] + randomness[1]) % self.q)
        return answer

    def test_well_formed_answer_verifies(self):
        self.assertTrue(self.build_answer(forged=False).verify(self.pk, min=0, max=1))

    def test_answer_outside_subgroup_is_rejected(self):
        answer = self.build_answer(forged=True)

        # the ballot is well formed apart from the subgroup violation: every proof
        # equation still holds, so only the membership check can catch it
        self.assertNotEqual(pow(answer.choices[0].alpha, self.q, self.p), 1)
        for choice_num, choice in enumerate(answer.choices):
            self.assertTrue(choice.verify_disjunctive_encryption_proof(
                self.plaintexts, answer.individual_proofs[choice_num],
                algs.EG_disjunctive_challenge_generator))

        self.assertFalse(answer.verify(self.pk, min=0, max=1))

    def test_cast_ballots_deserialize_into_this_implementation(self):
        self.assertIs(datatypes.legacy.EGCiphertext.WRAPPED_OBJ_CLASS, crypto_elgamal.Ciphertext)

    def test_group_membership_check_agrees_across_implementations(self):
        """
        it was drift between the two ElGamal implementations that let this through
        """
        randomness = self.rand.randrange(self.q)
        for ciphertext_class in (crypto_elgamal.Ciphertext, algs.EGCiphertext):
            well_formed = self.encrypt(1, randomness)
            outside = self.encrypt(1, randomness, outside_subgroup=True)
            for ciphertext in (well_formed, outside):
                ciphertext.__class__ = ciphertext_class

            self.assertTrue(well_formed.check_group_membership(self.pk))
            self.assertFalse(outside.check_group_membership(self.pk))

    def test_dh_proof_verify_uses_the_moduli_it_is_given(self):
        """
        both implementations of the DH tuple proof must verify from their arguments
        rather than from attributes the proof object does not carry
        """
        secret = self.rand.randrange(2, self.q)
        for proof_class in (crypto_elgamal.ZKProof, algs.EGZKProof):
            proof = proof_class.generate(self.g, self.pk.y, secret, self.p, self.q,
                                         algs.EG_fiatshamir_challenge_generator)
            self.assertTrue(proof.verify(
                self.g, self.pk.y, pow(self.g, secret, self.p), pow(self.pk.y, secret, self.p),
                self.p, self.q, algs.EG_fiatshamir_challenge_generator))


class BallotAnswerCountTests(TestCase):
    """
    each encrypted answer must carry exactly one choice per answer to its question
    """
    allow_database_queries = False

    def setUp(self):
        params = views.ELGAMAL_PARAMS
        keypair = algs.EGKeyPair()
        keypair.generate(params.p, params.q, params.g)
        self.pk = keypair.pk

    def make_election(self, num_answers, max=1):
        question = {'answers': ['answer %d' % i for i in range(num_answers)], 'min': 0, 'max': max}
        return SimpleNamespace(questions=[question], public_key=self.pk, hash='election-hash', uuid='election-uuid')

    def make_vote(self, num_answers, max=1):
        return homomorphic.EncryptedVote.fromElectionAndAnswers(self.make_election(num_answers, max), [[0]])

    def test_matching_answer_count_verifies(self):
        self.assertTrue(self.make_vote(3).verify(self.make_election(3)))
        self.assertTrue(self.make_vote(3, max=None).verify(self.make_election(3, max=None)))

    def test_one_fewer_choice_is_rejected(self):
        self.assertFalse(self.make_vote(2).verify(self.make_election(3)))

    def test_one_more_choice_is_rejected(self):
        self.assertFalse(self.make_vote(4).verify(self.make_election(3)))

    def test_missing_fields_are_rejected(self):
        vote = self.make_vote(3)
        vote.encrypted_answers[0].individual_proofs.pop()
        self.assertFalse(vote.verify(self.make_election(3)))

        vote = self.make_vote(3)
        vote.encrypted_answers[0].choices = None
        self.assertFalse(vote.verify(self.make_election(3)))

    def test_overall_proof_must_match_question_max(self):
        vote = self.make_vote(3)
        vote.encrypted_answers[0].overall_proof = None
        self.assertFalse(vote.verify(self.make_election(3)))

        # an approval question takes no overall proof
        self.assertFalse(self.make_vote(3).verify(self.make_election(3, max=None)))

    def test_tally_rejects_mismatched_vote_without_changing(self):
        tally = homomorphic.Tally(election=self.make_election(3))
        tally.add_vote(self.make_vote(3), verify_p=False)
        before = [(c.alpha, c.beta) for c in tally.tally[0]]

        for num_answers in (2, 4):
            with self.assertRaises(ValueError):
                tally.add_vote(self.make_vote(num_answers), verify_p=False)

        self.assertEqual([(c.alpha, c.beta) for c in tally.tally[0]], before)
        self.assertEqual(tally.num_tallied, 1)

        tally.add_vote(self.make_vote(3), verify_p=False)
        self.assertEqual(tally.num_tallied, 2)


class DatatypeTests(TestCase):
    fixtures = ['users.json', 'election.json']
    allow_database_queries = True

    def setUp(self):
        self.election = models.Election.objects.all()[0]
        self.election.generate_trustee(views.ELGAMAL_PARAMS)

    def test_instantiate(self):
        ld_obj = datatypes.LDObject.instantiate(self.election.get_helios_trustee(), '2011/01/Trustee')
        foo = ld_obj.serialize()

    def test_from_dict(self):
        ld_obj = datatypes.LDObject.fromDict({
                'y' : '1234',
                'p' : '23434',
                'g' : '2343243242',
                'q' : '2343242343434'}, type_hint = 'pkc/elgamal/PublicKey')

    def test_dictobject_from_dict(self):
        original_dict = {
            'A' : '35423432',
            'B' : '234324243'}
        ld_obj = datatypes.LDObject.fromDict(original_dict, type_hint = 'legacy/EGZKProofCommitment')

        self.assertEqual(original_dict, ld_obj.toDict())
        
        
        

##
## Black box tests
##

class DataFormatBlackboxTests(object):
    def setUp(self):
        self.election = models.Election.objects.all()[0]

    def assertEqualsToFile(self, response, file_path):
        with open(file_path) as expected:
            self.assertEqual(response.content, expected.read().encode('utf-8'))

    def test_election(self):
        response = self.client.get("/helios/elections/%s" % self.election.uuid, follow=False)
        self.assertEqualsToFile(response, self.EXPECTED_ELECTION_FILE)

    def test_election_metadata(self):
        response = self.client.get("/helios/elections/%s/meta" % self.election.uuid, follow=False)
        self.assertEqualsToFile(response, self.EXPECTED_ELECTION_METADATA_FILE)

    def test_voters_list(self):
        response = self.client.get("/helios/elections/%s/voters/" % self.election.uuid, follow=False)
        self.assertEqualsToFile(response, self.EXPECTED_VOTERS_FILE)

    def test_trustees_list(self):
        response = self.client.get("/helios/elections/%s/trustees/" % self.election.uuid, follow=False)
        self.assertEqualsToFile(response, self.EXPECTED_TRUSTEES_FILE)

    def test_ballots_list(self):
        response = self.client.get("/helios/elections/%s/ballots/" % self.election.uuid, follow=False)
        self.assertEqualsToFile(response, self.EXPECTED_BALLOTS_FILE)

## now we have a set of fixtures and expected results for various formats
## note how TestCase is used as a "mixin" here, so that the generic DataFormatBlackboxTests
## does not register as a set of test cases to run, but each concrete data format does.

@override_settings(
    HELIOS_LEGACY_BALLOT_CIPHERTEXT_CUTOFF_DAYS=None,
    HELIOS_LEGACY_VOTER_IDENTITY_CUTOFF_DAYS=None,
)
class LegacyElectionBlackboxTests(DataFormatBlackboxTests, TestCase):
    fixtures = ['legacy-data.json']
    allow_database_queries = True
    EXPECTED_ELECTION_FILE = 'helios/fixtures/legacy-election-expected.json'
    EXPECTED_ELECTION_METADATA_FILE = 'helios/fixtures/legacy-election-metadata-expected.json'
    EXPECTED_VOTERS_FILE = 'helios/fixtures/legacy-election-voters-expected.json'
    EXPECTED_TRUSTEES_FILE = 'helios/fixtures/legacy-trustees-expected.json'
    EXPECTED_BALLOTS_FILE = 'helios/fixtures/legacy-ballots-expected.json'

#class V3_1_ElectionBlackboxTests(DataFormatBlackboxTests, TestCase):
#    fixtures = ['v3.1-data.json']
#    EXPECTED_ELECTION_FILE = 'helios/fixtures/v3.1-election-expected.json'
#    EXPECTED_VOTERS_FILE = 'helios/fixtures/v3.1-election-voters-expected.json'
#    EXPECTED_TRUSTEES_FILE = 'helios/fixtures/v3.1-trustees-expected.json'
#    EXPECTED_BALLOTS_FILE = 'helios/fixtures/v3.1-ballots-expected.json'

class WebTest(django_webtest.WebTest):
    def assertStatusCode(self, response, status_code):
        actual_code = response.status_code if hasattr(response, 'status_code') else response.status_int
        if isinstance(status_code, (list, tuple)):
            assert actual_code in status_code, "%s instad of %s" % (actual_code, status_code)
        else:
            assert actual_code == status_code, "%s instad of %s" % (actual_code, status_code)


    def assertRedirects(self, response, url=None):
        """
        reimplement this in case it's a WebOp response
        and it seems to be screwing up in a few places too
        thus the localhost exception
        """
        self.assertStatusCode(response, (301, 302))
        location = None
        if hasattr(response, 'location'):
            location = response.location
        else:
            location = response['location']
        if url is not None:
            assert url in location, location
        #return super(django_webtest.WebTest, self).assertRedirects(response, url)
        #assert url in response.location, "redirected to %s instead of %s" % (response.location, url)


    def assertContains(self, response, text):
        self.assertStatusCode(response, 200)

        if hasattr(response, "testbody"):
            t = response.testbody
        elif hasattr(response, "body"):
            t = response.body
        else:
            t = response.content

        if isinstance(text, bytes):
            text = text.decode()
        if isinstance(t, bytes):
            t = t.decode()
        assert text in t, "missing text %s" % text


##
## overall operation of the system
##

class ElectionBlackboxTests(WebTest):
    fixtures = ['users.json', 'election.json']
    allow_database_queries = True

    def setUp(self):
        self.election = models.Election.objects.all()[0]
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')

    def setup_login(self, from_scratch=False, **kwargs):
        if from_scratch:
            # a bogus call to set up the session
            self.client.get("/")
        # set up the session
        session = self.client.session
        if kwargs:
            user = auth_models.User.objects.get(**kwargs)
        else:
            user = self.user
        session['user'] = {'type': user.user_type, 'user_id': user.user_id}
        session.save()

        # set up the app, too
        # this does not appear to work, boohoo
        #session = self.app.session
        #session['user'] = {'type': self.user.user_type, 'user_id': self.user.user_id}

    def clear_login(self):
        session = self.client.session
        del session['user']
        session.save()        

    def _upload_voters(self, content_bytes):
        from django.core.files.uploadedfile import SimpleUploadedFile
        f = SimpleUploadedFile("voters.csv", content_bytes, content_type="text/csv")
        return self.client.post("/helios/elections/%s/voters/upload" % self.election.uuid,
                                {'voters_file': f, 'csrf_token': self.client.session['csrf_token']})

    def test_upload_utf16_voter_file(self):
        # a UTF-16 CSV; decoding it as latin-1 left NUL characters that Postgres
        # refuses to store, which surfaced as a 500
        self.setup_login(from_scratch=True)
        self.client.get("/helios/elections/%s/voters/upload" % self.election.uuid)
        content = "password,v1,v1@example.com,Voter One\npassword,v2,v2@example.com,Voter Two\n".encode('utf-16')
        response = self._upload_voters(content)
        self.assertContains(response, "first few rows of this file")
        self.assertContains(response, "v1@example.com")

    def test_upload_excel_unicode_text_voter_file(self):
        # Excel's "Unicode Text" export: UTF-16 with a BOM, tab-separated, CRLF
        self.setup_login(from_scratch=True)
        self.client.get("/helios/elections/%s/voters/upload" % self.election.uuid)
        content = "password\tv1\tv1@example.com\tOne, Voter\r\npassword\tv2\tv2@example.com\tVoter Two\r\n".encode('utf-16')
        response = self._upload_voters(content)
        self.assertContains(response, "first few rows of this file")
        self.assertContains(response, "One, Voter")
        self.assertContains(response, "v2@example.com")

    def test_upload_voter_file_with_nul(self):
        self.setup_login(from_scratch=True)
        self.client.get("/helios/elections/%s/voters/upload" % self.election.uuid)
        response = self._upload_voters(b"password,v1,v1@example.com,Voter\x00 One\n")
        self.assertContains(response, "first few rows of this file")

    def test_upload_google_voter_without_email(self):
        # the admin sees the problem at upload instead of getting voters who can't vote
        self.setup_login(from_scratch=True)
        self.client.get("/helios/elections/%s/voters/upload" % self.election.uuid)
        response = self._upload_voters(b"google,voter@example.com\ngoogle,<someuser>\n")
        self.assertContains(response, "HOLD ON")
        self.assertContains(response, "must be the email address of the voter&#x27;s Google account")
        self.assertNotContains(response, 'name="confirm_p"')

    def test_confirm_voter_upload_twice(self):
        # a double click or a resubmit confirms with no pending file in the session
        self.setup_login(from_scratch=True)
        self.client.get("/helios/elections/%s/voters/upload" % self.election.uuid)
        self._upload_voters(b"password,v1,v1@example.com,Voter One\n")
        url = "/helios/elections/%s/voters/upload" % self.election.uuid
        response = self.client.post(url, {'confirm_p': "1", 'csrf_token': self.client.session['csrf_token']})
        run_queued_tasks()
        self.assertEqual(response.status_code, 302)
        response = self.client.post(url, {'confirm_p': "1", 'csrf_token': self.client.session['csrf_token']})
        run_queued_tasks()
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['location'].endswith("/helios/elections/%s/voters/list" % self.election.uuid))

    def test_private_election_view_with_deleted_session_voter(self):
        # a voter logs in, then the admin removes them; their session still
        # holds the old voter id, which used to raise Voter.DoesNotExist (500)
        self.election.private_p = True
        self.election.save()
        self.client.get("/")
        session = self.client.session
        session['CURRENT_VOTER_ID'] = 987654321
        session.save()
        response = self.client.get("/helios/elections/%s/view" % self.election.uuid)
        self.assertEqual(response.status_code, 302)
        self.assertIn("password_voter_login", response['location'])
        self.assertNotIn('CURRENT_VOTER_ID', self.client.session)

    def test_election_params(self):
        response = self.client.get("/helios/elections/params")
        self.assertEqual(response.content, views.ELGAMAL_PARAMS_LD_OBJECT.serialize().encode('utf-8'))

    def test_election_404(self):
        response = self.client.get("/helios/elections/foobar")
        self.assertStatusCode(response, 404)

    def test_election_bad_trustee(self):
        response = self.client.get("/helios/t/%s/foobar@bar.com/badsecret" % self.election.short_name)
        self.assertStatusCode(response, 404)

    def test_get_election_shortcut(self):
        response = self.client.get("/helios/e/%s" % self.election.short_name, follow=True)
        self.assertContains(response, self.election.description_bleached)
        
    def test_get_election_raw(self):
        response = self.client.get("/helios/elections/%s" % self.election.uuid, follow=False)
        self.assertEqual(response.content, self.election.toJSON().encode('utf-8'))
    
    def test_get_election(self):
        response = self.client.get("/helios/elections/%s/view" % self.election.uuid, follow=False)
        self.assertContains(response, self.election.description_bleached)

    def test_get_election_escapes_admin_name(self):
        self.election.admin.name = 'Ann <b>Lee</b> & Co'
        self.election.admin.save()
        response = self.client.get("/helios/elections/%s/view" % self.election.uuid, follow=False)
        self.assertContains(response, 'Ann &lt;b&gt;Lee&lt;/b&gt; &amp; Co')
        self.assertNotIn('<b>Lee</b>', response.content.decode())

    def test_get_election_questions(self):
        response = self.client.get("/helios/elections/%s/questions" % self.election.uuid, follow=False)
        for q in self.election.questions:
            self.assertContains(response, q['question'])
    
    def test_get_election_trustees(self):
        response = self.client.get("/helios/elections/%s/trustees" % self.election.uuid, follow=False)
        for t in self.election.trustee_set.all():
            self.assertContains(response, t.name)

    def test_get_election_voters(self):
        response = self.client.get("/helios/elections/%s/voters/list" % self.election.uuid, follow=False)
        # check total count of voters
        if self.election.num_voters == 0:
            self.assertContains(response, "no voters")
        else:
            self.assertContains(response, "(of %s)" % self.election.num_voters)

    def test_get_election_voters_bad_paging(self):
        # malformed paging parameters, as sent by scanners, fall back to defaults
        response = self.client.get("/helios/elections/%s/voters/list?limit=50%%27&page=2%%27&q=" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 200)

    def test_get_election_voters_page_past_end(self):
        # a page number past the end (old link, or a search that narrows the list)
        # falls back to the last page instead of a 500
        response = self.client.get("/helios/elections/%s/voters/list?page=999" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 200)
        response = self.client.get("/helios/elections/%s/voters/list?page=2&q=nobody-matches-this" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 200)

    def test_get_election_voters_bad_limit(self):
        # a zero or negative limit falls back to the default instead of a 500
        for limit in ["0", "-5"]:
            response = self.client.get("/helios/elections/%s/voters/list?limit=%s" % (self.election.uuid, limit), follow=False)
            self.assertEqual(response.status_code, 200)

    def test_cast_done_for_voter_without_a_vote(self):
        # a signed-in voter who hasn't cast (old tab, bookmark) used to get a 500;
        # they go back to the election instead of seeing a "vote cast" confirmation
        models.Voter.register_user_in_election(self.user, self.election)
        self.setup_login(from_scratch=True)
        response = self.client.get("/helios/elections/%s/cast_done" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['location'].endswith("/helios/elections/%s/view" % self.election.uuid))

    def test_get_missing_audited_ballot(self):
        self.election.frozen_at = datetime.datetime.utcnow()
        self.election.save()
        response = self.client.get("/helios/elections/%s/audited-ballots/?vote_hash=nonexistent" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 404)

    def test_get_audited_ballots_bad_paging(self):
        self.election.frozen_at = datetime.datetime.utcnow()
        self.election.save()
        response = self.client.get("/helios/elections/%s/audited-ballots/?limit=x&offset=y" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 200)

    def test_get_ballots_after_with_microseconds(self):
        # cast_at is published as str(datetime), with microseconds, and clients page with it
        response = self.client.get("/helios/elections/%s/ballots/?limit=200&after=2017-10-17%%2005%%3A08%%3A27.938681" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_get_ballots_after_without_microseconds(self):
        response = self.client.get("/helios/elections/%s/ballots/?after=2017-10-17%%2005%%3A08%%3A27" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 200)

    def test_get_ballots_bad_params(self):
        response = self.client.get("/helios/elections/%s/ballots/?after=yesterday" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 400)
        response = self.client.get("/helios/elections/%s/ballots/?limit=x" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 400)
        response = self.client.get("/helios/elections/%s/ballots/?limit=-1" % self.election.uuid, follow=False)
        self.assertEqual(response.status_code, 400)

    def test_get_election_voters_raw(self):
        response = self.client.get("/helios/elections/%s/voters/" % self.election.uuid, follow=False)
        self.assertEqual(len(response.json()), self.election.num_voters)
        
    def test_election_creation_not_logged_in(self):
        response = self.client.post("/helios/elections/new", {
                "short_name" : "test-complete",
                "name" : "Test Complete",
                "description" : "A complete election test",
                "election_type" : "referendum",
                "use_voter_aliases": "0",
                "use_advanced_audit_features": "1",
                "private_p" : "False"})

        self.assertRedirects(response, "/auth/?return_url=/helios/elections/new")
    
    def test_election_edit(self):
        self.setup_login(from_scratch=True)
        response = self.client.get("/helios/elections/%s/edit" % self.election.uuid)
        response = self.client.post("/helios/elections/%s/edit" % self.election.uuid, {
                "short_name" : self.election.short_name + "-2",
                "name" : self.election.name,
                "description" : self.election.description,
                "election_type" : self.election.election_type,
                "use_voter_aliases": self.election.use_voter_aliases,
                'csrf_token': self.client.session['csrf_token']
                })

        self.assertRedirects(response, "/helios/elections/%s/view" % self.election.uuid)

        new_election = models.Election.objects.get(uuid = self.election.uuid)
        self.assertEqual(new_election.short_name, self.election.short_name + "-2")

    def test_site_announcement(self):
        self.setup_login(from_scratch=True, user_id='mccio@github.com', user_type='google')
        response = self.client.get("/")
        self.assertNotContains(response, "announcement-banner")
        response = self.client.post("/helios/stats/announcement", {
                "text": "Maintenance <b>tonight</b> & tomorrow",
                "csrf_token": self.client.session['csrf_token']}, follow=False)
        self.assertRedirects(response, "/helios/stats/")
        response = self.client.get("/")
        self.assertContains(response, "Maintenance &lt;b&gt;tonight&lt;/b&gt; &amp; tomorrow")
        response = self.client.get("/helios/elections/%s/view" % self.election.uuid)
        self.assertContains(response, "announcement-banner")
        response = self.client.post("/helios/stats/announcement", {
                "text": "", "csrf_token": self.client.session['csrf_token']}, follow=False)
        response = self.client.get("/")
        self.assertNotContains(response, "announcement-banner")

        self.setup_login()
        response = self.client.post("/helios/stats/announcement", {
                "text": "hi", "csrf_token": self.client.session['csrf_token']}, follow=False)
        self.assertStatusCode(response, 403)
        self.assertEqual(models.SiteAnnouncement.current_text(), "")

    def test_get_election_stats(self):
        self.setup_login(from_scratch=True, user_id='mccio@github.com', user_type='google')
        DBTaskResult.objects.create(
            status=TaskResultStatus.FAILED, task_path='helios.tasks.election_compute_tally',
            args_kwargs={'args': [], 'kwargs': {}}, backend_name='default', run_after=timezone.now(),
            finished_at=timezone.now())
        response = self.client.get("/helios/stats/", follow=False)
        self.assertStatusCode(response, 200)
        self.assertContains(response, "<b>1</b> failed in the last day")
        response = self.client.post("/helios/stats/force-queue", {
                "csrf_token": self.client.session['csrf_token']}, follow=False)
        self.assertRedirects(response, "/helios/stats/")
        response = self.client.get("/helios/stats/elections", follow=False)
        self.assertStatusCode(response, 200)
        response = self.client.get("/helios/stats/problem-elections", follow=False)
        self.assertStatusCode(response, 200)
        response = self.client.get("/helios/stats/recent-votes", follow=False)
        self.assertStatusCode(response, 200)
        self.clear_login()
        response = self.client.get("/helios/stats/", follow=False)
        self.assertStatusCode(response, 403)
        self.setup_login()
        response = self.client.get("/helios/stats/", follow=False)
        self.assertStatusCode(response, 403)
        self.clear_login()

    def test_stats_recent_votes(self):
        self.setup_login(from_scratch=True, user_id='mccio@github.com', user_type='google')
        voter = models.Voter.objects.create(uuid=str(uuid.uuid4()), election=self.election, voter_login_id='v1',
                                            voter_name='V1', voter_email='v1@example.com')
        for hours_ago in (1, 2, 30):
            cast_vote = models.CastVote.objects.create(voter=voter, vote_hash='hash%d' % hours_ago)
            models.CastVote.objects.filter(id=cast_vote.id).update(
                cast_at=datetime.datetime.utcnow() - datetime.timedelta(hours=hours_ago))

        response = self.client.get("/helios/stats/recent-votes", follow=False)
        self.assertContains(response, '%s</a>' % self.election.name)
        self.assertContains(response, "2 recently cast votes")

        self.election.soft_delete()
        response = self.client.get("/helios/stats/recent-votes", follow=False)
        self.assertNotContains(response, "recently cast votes")

    def _setup_complete_election(self, election_params=None):
        "do the setup part of a whole election"

        # REPLACE with params?
        self.setup_login(from_scratch=True)

        # create the election
        full_election_params = {
            "short_name" : "test-complete",
            "name" : "Test Complete",
            "description" : "A complete election test",
            "election_type" : "referendum",
            "use_voter_aliases": "0",
            "use_advanced_audit_features": "1",
            "private_p" : "False",
            'csrf_token': self.client.session['csrf_token']
        }

        # override with the given
        full_election_params.update(election_params or {})

        response = self.client.post("/helios/elections/new", full_election_params)
        self.assertRedirects(response)

        # we are redirected to the election, let's extract the ID out of the URL
        election_id = re.search('/elections/([^/]+)/', str(response['location']))
        self.assertIsNotNone(election_id, "Election id not found in redirect: %s" % str(response['location']))
        election_id = election_id.group(1)

        # helios is automatically added as a trustee

        # check that helios is indeed a trustee
        response = self.client.get("/helios/elections/%s/trustees/view" % election_id)
        self.assertContains(response, "Trustee #1")

        # add a few voters with an improperly placed email address
        FILE = "helios/fixtures/voter-badfile.csv"
        voters_file = open(FILE)
        response = self.client.post("/helios/elections/%s/voters/upload" % election_id, {'voters_file': voters_file, 'csrf_token': self.client.session['csrf_token']})
        voters_file.close()
        self.assertContains(response, "HOLD ON")

        # add a few voters, via file upload
        # this file now includes a UTF-8 encoded unicode character
        # yes I know that's not how you spell Ernesto.
        # I just needed some unicode quickly.
        FILE = "helios/fixtures/voter-file.csv"
        voters_file = open(FILE)
        response = self.client.post("/helios/elections/%s/voters/upload" % election_id, {'voters_file': voters_file, 'csrf_token': self.client.session['csrf_token']})
        voters_file.close()
        self.assertContains(response, "first few rows of this file")

        # now we confirm the upload
        response = self.client.post("/helios/elections/%s/voters/upload" % election_id, {'confirm_p': "1", 'csrf_token': self.client.session['csrf_token']})
        run_queued_tasks()
        self.assertRedirects(response, "/helios/elections/%s/voters/list" % election_id)

        # Try a latin-1 encoded file
        FILE = "helios/fixtures/voter-file-latin1.csv"
        voters_file = open(FILE, mode='rb')
        response = self.client.post("/helios/elections/%s/voters/upload" % election_id, {'voters_file': voters_file, 'csrf_token': self.client.session['csrf_token']})
        voters_file.close()
        self.assertContains(response, "first few rows of this file")
        
        # and we want to check that there are now voters
        response = self.client.get("/helios/elections/%s/voters/" % election_id)
        NUM_VOTERS = 4
        self.assertEqual(len(response.json()), NUM_VOTERS)

        # let's get a single voter
        single_voter = models.Election.objects.get(uuid = election_id).voter_set.all()[0]
        response = self.client.get("/helios/elections/%s/voters/%s" % (election_id, single_voter.uuid))
        self.assertContains(response, '"uuid": "%s"' % single_voter.uuid)

        response = self.client.get("/helios/elections/%s/voters/foobar" % election_id)
        self.assertStatusCode(response, 404)
        
        # add questions
        response = self.client.post("/helios/elections/%s/save_questions" % election_id, {
                'questions_json': utils.to_json([{"answer_urls": ["http://example.com",None], "answers": ["Alice", "Bob"], "choice_type": "approval", "max": 1, "min": 0, "question": "Who should be president?", "result_type": "absolute", "short_name": "Who should be president?", "tally_type": "homomorphic"}]),
                'csrf_token': self.client.session['csrf_token']})

        self.assertContains(response, "SUCCESS")

        # freeze election
        response = self.client.post("/helios/elections/%s/freeze" % election_id, {
                "csrf_token" : self.client.session['csrf_token']})
        self.assertRedirects(response, "/helios/elections/%s/view" % election_id)

        # email the voters
        num_messages_before = len(mail.outbox)
        response = self.client.post("/helios/elections/%s/voters/email" % election_id, {
                "csrf_token" : self.client.session['csrf_token'],
                "subject" : "your password",
                "body" : "time to vote",
                "suppress_election_links" : "0",
                "send_to" : "all"
                })
        run_queued_tasks()
        self.assertRedirects(response, "/helios/elections/%s/view" % election_id)
        num_messages_after = len(mail.outbox)
        self.assertEqual(num_messages_after - num_messages_before, NUM_VOTERS)

        email_message = mail.outbox[num_messages_before]
        assert "your password" in email_message.subject, "bad subject in email"

        # get the username and password
        username = re.search('voter ID: (.*)', email_message.body).group(1)
        password = re.search('password: (.*)', email_message.body).group(1)

        # now log out as administrator
        self.clear_login()
        self.assertEqual('user' in self.client.session, False)

        # return the voter username and password to vote
        return election_id, username, password

    def _cast_ballot(self, election_id, username, password, need_login=True, check_user_logged_in=False):
        """
        check_user_logged_in looks for the "you're already logged" message
        """
        from helios.workflows import homomorphic

        # get the election and generate an encrypted vote
        election = models.Election.objects.get(uuid=election_id)
        answers = [[1]]
        ev = homomorphic.EncryptedVote.fromElectionAndAnswers(election, answers)
        the_ballot = ev.ld_object.includeRandomness().toJSONDict()

        # verify randomness is present
        assert 'randomness' in the_ballot['answers'][0], "no randomness"
        assert len(the_ballot['answers'][0]['randomness']) == 2, "not enough randomness"

        # parse it as an encrypted vote, and re-serialize it
        ballot = datatypes.LDObject.fromDict(the_ballot, type_hint='legacy/EncryptedVote')
        encrypted_vote = ballot.serialize()
        
        # cast the ballot
        response = self.app.post("/helios/elections/%s/cast" % election_id,
                   params={'encrypted_vote': encrypted_vote})
        self.assertRedirects(response, "%s/helios/elections/%s/cast_confirm" % (settings.SECURE_URL_HOST, election_id))

        cast_confirm_page = response.follow()
        
        if need_login:
            if check_user_logged_in:
                self.assertContains(cast_confirm_page, "You are logged in as")
                self.assertContains(cast_confirm_page, "requires election-specific credentials")

            # set the form
            login_form = cast_confirm_page.form
            login_form['voter_id'] = username
            login_form['password'] = password

            response = login_form.submit()
            run_queued_tasks()
        else:
            # here we should be at the cast-confirm page and logged in
            self.assertContains(cast_confirm_page, "CAST this ballot")

            # confirm the vote, now with the actual form
            cast_form = cast_confirm_page.form
        
            if 'status_update' in list(cast_form.fields.keys()):
                cast_form['status_update'] = False
            response = cast_form.submit()
            run_queued_tasks()

        self.assertRedirects(response, "%s/helios/elections/%s/cast_done" % (settings.URL_HOST, election_id))

        # at this point an email should have gone out to the user
        # at position num_messages after, since that was the len() before we cast this ballot
        email_message = mail.outbox[len(mail.outbox) - 1]
        url = re.search('https?://[^/]+(/[^ \n]*)', email_message.body).group(1)

        # check that we can get at that URL
        if not need_login:
            # confusing piece: if need_login is True, that means it was a public election
            # that required login before casting a ballot.
            # so if need_login is False, it was a private election, and we do need to re-login here
            # we need to re-login if it's a private election, because all data, including ballots
            # is otherwise private
            login_page = self.app.get("/helios/elections/%s/password_voter_login" % election_id)

            # if we redirected, that's because we can see the page, I think
            if login_page.status_int != 302:
                login_form = login_page.form
                
                # try with extra spaces
                login_form['voter_id'] = '  ' + username + '   '
                login_form['password'] = '  ' + password + '      '
                login_form.submit()
            
        response = self.app.get(url, auto_follow=True)
        self.assertContains(response, ballot.hash)
        self.assertContains(response, html_escape(encrypted_vote))

        # if we request the redirect to cast_done, the voter should be logged out, but not the user
        response = self.app.get("/helios/elections/%s/cast_done" % election_id)

        # FIXME: how to check this? We can't do it by checking session that we're doign webtes
        # assert not self.client.session.has_key('CURRENT_VOTER')

    def _do_tally(self, election_id):
        # log back in as administrator
        self.setup_login()

        # encrypted tally
        response = self.client.post("/helios/elections/%s/compute_tally" % election_id, {
                "csrf_token" : self.client.session['csrf_token']                
                })
        run_queued_tasks()
        self.assertRedirects(response, "/helios/elections/%s/view" % election_id)

        # should trigger helios decryption automatically
        self.assertNotEqual(models.Election.objects.get(uuid=election_id).get_helios_trustee().decryption_proofs, None)

        # combine decryptions
        response = self.client.post("/helios/elections/%s/combine_decryptions" % election_id, {
                "csrf_token" : self.client.session['csrf_token'],
                })

        # after tallying, we now go back to election_view
        self.assertRedirects(response, "/helios/elections/%s/view" % election_id)

        # check that we can't get the tally yet
        response = self.client.get("/helios/elections/%s/result" % election_id)
        self.assertStatusCode(response, 403)

        # release
        response = self.client.post("/helios/elections/%s/release_result" % election_id, {
                "csrf_token" : self.client.session['csrf_token'],
                })

        # check that tally matches
        response = self.client.get("/helios/elections/%s/result" % election_id)
        self.assertEqual(response.json(), [[0,1]])
        
    def test_do_complete_election(self):
        election_id, username, password = self._setup_complete_election()
        
        # cast a ballot while not logged in
        self._cast_ballot(election_id, username, password, check_user_logged_in=False)

        # cast a ballot while logged in as a user (not a voter)
        self.setup_login()

        ## for now the above does not work, it's a testing problem
        ## where the cookie isn't properly set. We'll have to figure this out.
        ## FIXME FIXME FIXME 
        #self._cast_ballot(election_id, username, password, check_user_logged_in=True)
        self._cast_ballot(election_id, username, password, check_user_logged_in=False)
        self.clear_login()

        self._do_tally(election_id)

    def test_cast_vote_not_stored_without_verification_task(self):
        election_id, username, password = self._setup_complete_election()
        with mock.patch('helios.views.tasks.cast_vote_verify_and_store') as verify_task:
            verify_task.enqueue.side_effect = RuntimeError("queue unavailable")
            with self.assertRaises(RuntimeError):
                self._cast_ballot(election_id, username, password)
        self.assertFalse(models.CastVote.objects.filter(voter__election__uuid=election_id).exists())

    def test_do_complete_election_private(self):
        # private election
        election_id, username, password = self._setup_complete_election({'private_p' : "True"})

        # get the password_voter_login_form via the front page
        # (which will test that redirects are doing the right thing)
        response = self.app.get("/helios/elections/%s/view" % election_id)

        # ensure it redirects
        self.assertRedirects(response, "/helios/elections/%s/password_voter_login?%s" % (election_id, urlencode({"return_url": "/helios/elections/%s/view" % election_id})))

        login_form = response.follow().form

        login_form['voter_id'] = username
        login_form['password'] = password

        response = login_form.submit()
        run_queued_tasks()
        self.assertRedirects(response, "/helios/elections/%s/view" % election_id)

        self._cast_ballot(election_id, username, password, need_login = False)
        self._do_tally(election_id)

    def test_election_voters_eligibility(self):
        # create the election
        self.setup_login(from_scratch=True)
        response = self.client.post("/helios/elections/new", {
                "short_name" : "test-eligibility",
                "name" : "Test Eligibility",
                "description" : "An election test for voter eligibility",
                "election_type" : "election",
                "use_voter_aliases": "0",
                "use_advanced_audit_features": "1",
                "private_p" : "False",
                'csrf_token': self.client.session['csrf_token']})

        election_id = re.match("(.*)/elections/(.*)/view", str(response['Location']))
        self.assertIsNotNone(election_id, "Election id not found in redirect: %s" % str(response['Location']))
        election_id = election_id.group(2)

        # update eligiblity
        response = self.client.post("/helios/elections/%s/voters/eligibility" % election_id, {
                "csrf_token" : self.client.session['csrf_token'],
                "eligibility": "openreg"})

        self.clear_login()
        response = self.client.get("/helios/elections/%s/voters/list" % election_id)
        self.assertContains(response, "Anyone can vote")

        self.setup_login()
        response = self.client.post("/helios/elections/%s/voters/eligibility" % election_id, {
                "csrf_token" : self.client.session['csrf_token'],
                "eligibility": "closedreg"})

        self.clear_login()
        response = self.client.get("/helios/elections/%s/voters/list" % election_id)
        self.assertContains(response, "Only the voters listed here")

    def test_multiple_voter_uploads_with_aliases(self):
        """Test that uploading multiple voter files with aliases generates unique sequential aliases"""
        self.setup_login(from_scratch=True)

        # Create election with voter aliases enabled
        response = self.client.post("/helios/elections/new", {
            "short_name": "test-aliases",
            "name": "Test Voter Aliases",
            "description": "Testing multiple voter uploads with aliases",
            "election_type": "referendum",
            "use_voter_aliases": "1",
            "use_advanced_audit_features": "1",
            "private_p": "False",
            "csrf_token": self.client.session["csrf_token"]
        })
        self.assertRedirects(response)

        election_id = re.search('/elections/([^/]+)/', str(response['location'])).group(1)
        election = models.Election.objects.get(uuid=election_id)
        self.assertTrue(election.use_voter_aliases)

        # Upload first voter file (4 voters)
        with open("helios/fixtures/voter-file.csv") as f:
            response = self.client.post(
                "/helios/elections/%s/voters/upload" % election_id,
                {"voters_file": f, "csrf_token": self.client.session["csrf_token"]}
            )
        self.assertContains(response, "first few rows")

        # Confirm first upload
        response = self.client.post(
            "/helios/elections/%s/voters/upload" % election_id,
            {"confirm_p": "1", "csrf_token": self.client.session["csrf_token"]}
        )
        run_queued_tasks()
        self.assertRedirects(response, "/helios/elections/%s/voters/list" % election_id)

        # Verify first batch - should have 4 voters with aliases V1-V4
        election.refresh_from_db()
        self.assertEqual(election.voter_set.count(), 4)
        first_aliases = sorted([v.alias for v in election.voter_set.all()])
        self.assertEqual(first_aliases, ["V1", "V2", "V3", "V4"])

        # Upload second voter file (3 more voters)
        with open("helios/fixtures/voter-file-2.csv") as f:
            response = self.client.post(
                "/helios/elections/%s/voters/upload" % election_id,
                {"voters_file": f, "csrf_token": self.client.session["csrf_token"]}
            )
        self.assertContains(response, "first few rows")

        # Confirm second upload
        response = self.client.post(
            "/helios/elections/%s/voters/upload" % election_id,
            {"confirm_p": "1", "csrf_token": self.client.session["csrf_token"]}
        )
        run_queued_tasks()
        self.assertRedirects(response, "/helios/elections/%s/voters/list" % election_id)

        # Verify all 7 voters have unique sequential aliases V1-V7
        election.refresh_from_db()
        self.assertEqual(election.voter_set.count(), 7)
        all_aliases = sorted([v.alias for v in election.voter_set.all()])
        self.assertEqual(all_aliases, ["V1", "V2", "V3", "V4", "V5", "V6", "V7"])

        # Verify the second batch got V5-V7 (continuing from first batch)
        for voter_id in ["voter8", "voter9", "voter10"]:
            voter = election.voter_set.get(voter_login_id=voter_id)
            alias_num = int(voter.alias[1:])
            self.assertGreaterEqual(alias_num, 5,
                f"Voter {voter_id} should have alias >= V5, got {voter.alias}")

    def test_do_complete_election_with_trustees(self):
        """
        FIXME: do the this test
        """
        pass

    def test_voters_clear(self):
        """Test clearing all voters from an unfrozen election"""
        self.setup_login(from_scratch=True)

        # Create a new election
        response = self.client.post("/helios/elections/new", {
            "short_name": "test-clear-voters",
            "name": "Test Clear Voters",
            "description": "Testing clearing all voters",
            "election_type": "referendum",
            "use_voter_aliases": "0",
            "use_advanced_audit_features": "1",
            "private_p": "True",
            "csrf_token": self.client.session["csrf_token"]
        })
        self.assertRedirects(response)

        election_id = re.search('/elections/([^/]+)/', str(response['location'])).group(1)
        election = models.Election.objects.get(uuid=election_id)

        # Upload voters
        with open("helios/fixtures/voter-file.csv") as f:
            response = self.client.post(
                "/helios/elections/%s/voters/upload" % election_id,
                {"voters_file": f, "csrf_token": self.client.session["csrf_token"]}
            )
        self.assertContains(response, "first few rows")

        # Confirm upload
        response = self.client.post(
            "/helios/elections/%s/voters/upload" % election_id,
            {"confirm_p": "1", "csrf_token": self.client.session["csrf_token"]}
        )
        run_queued_tasks()
        self.assertRedirects(response, "/helios/elections/%s/voters/list" % election_id)

        # Verify voters were added
        election.refresh_from_db()
        initial_voter_count = election.voter_set.count()
        self.assertGreater(initial_voter_count, 0)

        # Clear all voters
        response = self.client.post(
            "/helios/elections/%s/voters/clear" % election_id,
            {"csrf_token": self.client.session["csrf_token"]}
        )
        self.assertRedirects(response, "/helios/elections/%s/voters/list" % election_id)

        # Verify all voters were removed
        election.refresh_from_db()
        self.assertEqual(election.voter_set.count(), 0)

        # Verify it was logged
        logs = list(election.get_log().all())
        self.assertTrue(any("voters cleared" in log.log.lower() for log in logs))

    def test_voters_clear_requires_admin(self):
        """Test that only admins can clear voters"""
        # Use existing election from fixture
        election = self.election

        # Try to clear without being logged in
        response = self.client.post(
            "/helios/elections/%s/voters/clear" % election.uuid,
            {"csrf_token": "fake"}
        )
        # Should get permission denied (403) since not authenticated
        self.assertStatusCode(response, 403)

    def test_voters_clear_blocked_when_frozen(self):
        """Test that clearing voters is blocked when election is frozen"""
        self.setup_login(from_scratch=True)

        # Create a new election
        response = self.client.post("/helios/elections/new", {
            "short_name": "test-clear-frozen",
            "name": "Test Clear Frozen",
            "description": "Testing clearing voters on frozen election",
            "election_type": "referendum",
            "use_voter_aliases": "0",
            "use_advanced_audit_features": "1",
            "private_p": "True",
            "csrf_token": self.client.session["csrf_token"]
        })
        self.assertRedirects(response)

        election_id = re.search('/elections/([^/]+)/', str(response['location'])).group(1)
        election = models.Election.objects.get(uuid=election_id)

        # Add voters
        with open("helios/fixtures/voter-file.csv") as f:
            self.client.post(
                "/helios/elections/%s/voters/upload" % election_id,
                {"voters_file": f, "csrf_token": self.client.session["csrf_token"]}
            )
        self.client.post(
            "/helios/elections/%s/voters/upload" % election_id,
            {"confirm_p": "1", "csrf_token": self.client.session["csrf_token"]}
        )
        run_queued_tasks()

        # Add a question
        self.client.post("/helios/elections/%s/save_questions" % election_id, {
            "questions_json": '[{"answer_urls":[null,null],"answers":["Yes","No"],"choice_type":"approval","max":1,"min":0,"question":"Test?","result_type":"absolute","short_name":"test","tally_type":"homomorphic"}]',
            "csrf_token": self.client.session["csrf_token"]
        })

        # Freeze the election
        self.client.post("/helios/elections/%s/freeze" % election_id, {
            "csrf_token": self.client.session["csrf_token"]
        })

        # Verify election is frozen
        election.refresh_from_db()
        self.assertIsNotNone(election.frozen_at)

        # Try to clear voters - should fail with 403
        response = self.client.post(
            "/helios/elections/%s/voters/clear" % election_id,
            {"csrf_token": self.client.session["csrf_token"]}
        )
        self.assertStatusCode(response, 403)


class ElectionDeleteViewTests(WebTest):
    fixtures = ['users.json', 'election.json']
    allow_database_queries = True

    def setUp(self):
        self.election = models.Election.objects.all()[0]
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')

    def setup_login(self, from_scratch=False):
        if from_scratch:
            self.client.get("/")
        session = self.client.session
        session['user'] = {'type': self.user.user_type, 'user_id': self.user.user_id}
        session.save()

    def test_delete_with_post(self):
        """Test soft deleting an election via POST"""
        self.setup_login(from_scratch=True)

        # Verify election is not deleted initially
        self.assertFalse(self.election.is_deleted)

        # POST to delete endpoint
        response = self.client.post(
            "/helios/elections/%s/delete" % self.election.uuid,
            {"delete_p": "1", "csrf_token": self.client.session.get("csrf_token", "")}
        )
        self.assertRedirects(response)

        # Election should be soft deleted
        election = models.Election.objects_with_deleted.get(uuid=self.election.uuid)
        self.assertTrue(election.is_deleted)
        self.assertIsNotNone(election.deleted_at)

        # Should not appear in default queries
        elections = models.Election.objects.filter(uuid=self.election.uuid)
        self.assertEqual(len(elections), 0)

    def test_delete_requires_admin(self):
        """Test that only election admins can delete"""
        # Don't log in - should get permission denied
        response = self.client.post(
            "/helios/elections/%s/delete" % self.election.uuid,
            {"delete_p": "1", "csrf_token": "fake"}
        )
        self.assertStatusCode(response, 403)

        # Election should not be deleted
        election = models.Election.objects_with_deleted.get(uuid=self.election.uuid)
        self.assertFalse(election.is_deleted)

    def test_deleted_election_not_accessible_to_non_admins(self):
        """Test that deleted elections return 404 for non-admin users"""
        # Soft delete the election
        self.election.soft_delete()

        # Try to access as non-admin (not logged in)
        response = self.client.get("/helios/elections/%s/view" % self.election.uuid)
        self.assertStatusCode(response, 404)

    def test_deleted_election_not_accessible_to_election_admins(self):
        """Test that deleted elections return 404 even for election admins"""
        self.setup_login(from_scratch=True)

        # Soft delete the election
        self.election.soft_delete()

        # Election admin should not be able to access it
        response = self.client.get("/helios/elections/%s/view" % self.election.uuid)
        self.assertStatusCode(response, 404)


class EmailOptOutTests(TestCase):
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')

    def test_email_hashing(self):
        """Test email hashing utility function"""
        email = "test@example.com"
        hash1 = utils.hash_email(email)
        hash2 = utils.hash_email(email.upper())  # Should be same after normalization
        hash3 = utils.hash_email("  " + email + "  ")  # Should be same after strip
        
        self.assertEqual(hash1, hash2)
        self.assertEqual(hash1, hash3)
        self.assertEqual(len(hash1), 64)  # SHA-256 hex length

    def test_hmac_generation_and_verification(self):
        """Test HMAC confirmation code generation and verification"""
        email = "test@example.com"
        action = "optout"
        
        code = utils.generate_email_confirmation_code(email, action)
        self.assertIsNotNone(code)
        self.assertEqual(len(code), 64)  # SHA-256 hex length
        
        # Valid verification
        self.assertTrue(utils.verify_email_confirmation_code(email, action, code))
        
        # Invalid verifications
        self.assertFalse(utils.verify_email_confirmation_code(email, "optin", code))  # Wrong action
        self.assertFalse(utils.verify_email_confirmation_code("other@example.com", action, code))  # Wrong email
        self.assertFalse(utils.verify_email_confirmation_code(email, action, "invalidcode"))  # Wrong code

    def test_email_opt_out_model(self):
        """Test EmailOptOut model functionality"""
        email = "test@example.com"
        
        # Initially not opted out
        self.assertFalse(models.EmailOptOut.is_opted_out(email))
        
        # Add opt-out
        opt_out = models.EmailOptOut.add_opt_out(email, "test-agent", "127.0.0.1")
        self.assertIsNotNone(opt_out)
        
        # Now should be opted out
        self.assertTrue(models.EmailOptOut.is_opted_out(email))
        
        # Adding again should return existing record
        opt_out2 = models.EmailOptOut.add_opt_out(email)
        self.assertEqual(opt_out.id, opt_out2.id)
        
        # Remove opt-out
        removed = models.EmailOptOut.remove_opt_out(email)
        self.assertTrue(removed)
        
        # Should no longer be opted out
        self.assertFalse(models.EmailOptOut.is_opted_out(email))
        
        # Removing again should return False
        removed2 = models.EmailOptOut.remove_opt_out(email)
        self.assertFalse(removed2)

    def test_voter_registration_with_opted_out_email(self):
        """Test that voter registration fails for opted-out emails"""
        email = "opted-out@example.com"
        
        # Opt out the email
        models.EmailOptOut.add_opt_out(email)
        
        # Create a user with opted-out email
        user = auth_models.User.objects.create(
            user_type='password',
            user_id=email,
            name='Test User'
        )
        
        # Create an election
        election, _ = models.Election.get_or_create(
            short_name='test-optout',
            name='Test Opt-Out Election',
            description='Test Election for Opt-Out',
            admin=self.user
        )
        
        # Trying to register should raise ValueError
        with self.assertRaises(ValueError):
            models.Voter.register_user_in_election(user, election)

    def test_opted_out_check_in_tasks(self):
        """Test that tasks check for opted-out status correctly"""
        email = "voter@example.com"
        
        # Create an election and voter  
        election, _ = models.Election.get_or_create(
            short_name='test-email',
            name='Test Email Election', 
            description='Test Election for Email',
            admin=self.user
        )
        
        voter = models.Voter.objects.create(
            uuid=str(uuid.uuid4()),
            election=election,
            voter_email=email,
            voter_name="Test Voter"
        )
        
        # Test the opt-out checking logic directly
        # Before opt-out, voter should not be skipped
        self.assertFalse(models.EmailOptOut.is_opted_out(email))
        
        from unittest.mock import patch
        
        # Test that single_voter_email DOES send emails before opt-out
        with patch.object(models.Voter, 'send_message') as mock_send_message:
            
            # Verify voter setup
            self.assertEqual(voter.voter_email, email)
            self.assertFalse(models.EmailOptOut.is_opted_out(email))
            
            # Call single_voter_email before opt-out is applied
            tasks.single_voter_email.call(voter.uuid, "email/simple_subject.txt", "email/simple_body.txt", {})
            
            # The send_message method should have been called because voter is not opted out
            mock_send_message.assert_called_once()
        
        # Now opt out the email
        models.EmailOptOut.add_opt_out(email)
        
        # After opt-out, voter should be skipped
        self.assertTrue(models.EmailOptOut.is_opted_out(email))
        
        # Test that single_voter_email does NOT send emails after opt-out
        with patch.object(models.Voter, 'send_message') as mock_send_message:
            
            # Call single_voter_email after opt-out is applied
            tasks.single_voter_email.call(voter.uuid, "email/simple_subject.txt", "email/simple_body.txt", {})
            
            # The send_message method should not have been called because voter is opted out
            mock_send_message.assert_not_called()

    def test_email_contains_unsubscribe_link(self):
        """Test that emails sent to voters contain unsubscribe links"""
        from helios.view_utils import render_template_raw
        
        email = "voter@example.com"
        
        # Create an election and voter
        election, _ = models.Election.get_or_create(
            short_name='test-unsubscribe',
            name='Test Unsubscribe Election',
            description='Test Election for Unsubscribe Links',
            admin=self.user
        )
        
        voter = models.Voter.objects.create(
            uuid=str(uuid.uuid4()),
            election=election,
            voter_email=email,
            voter_name="Test Voter"
        )
        
        # Generate the unsubscribe URL as the task would
        unsubscribe_code = utils.generate_email_confirmation_code(email, 'optout')
        
        # Prepare template context similar to what single_voter_email does
        template_vars = {
            'election': election,
            'voter': voter,
            'election_url': 'http://example.com/election/123',
            'election_vote_url': 'http://example.com/election/123/vote',
            'custom_message': 'Please vote!',
            'unsubscribe_url': f'http://example.com/optout/confirm/{email}/{unsubscribe_code}/',
            'unsubscribe_code': unsubscribe_code
        }
        
        # Render the email body template
        body = render_template_raw(None, 'email/vote_body.txt', template_vars)
        
        # Verify the unsubscribe link is in the body
        self.assertIn('To stop receiving all emails from Helios', body)
        self.assertIn('/optout/confirm/', body)
        self.assertIn(email, body)
        self.assertIn(unsubscribe_code, body)

    def test_plaintext_email_is_not_html_escaped(self):
        """Names, voter IDs and subjects with &, ' or < must reach voters as typed."""
        election, _ = models.Election.get_or_create(
            short_name='test-plaintext-email',
            name='Board & "Council" <2026>',
            description='Test Election',
            admin=self.user
        )
        voter = models.Voter(
            uuid=str(uuid.uuid4()),
            election=election,
            voter_login_id="o'brien&co@example.com",
            voter_email="o'brien&co@example.com",
            voter_name="O'Brien & <Co>"
        )
        voter.generate_password()
        voter.save()

        num_messages_before = len(mail.outbox)
        tasks.single_voter_email.call(voter.uuid, 'email/vote_subject.txt', 'email/vote_body.txt', {
            'custom_subject': 'Vote now: A & B',
            'custom_message': 'Questions? Ask Q&A',
            'election_vote_url': 'http://example.com/vote?a=1&b=2',
            'election_url': 'http://example.com/election',
        })

        self.assertEqual(len(mail.outbox), num_messages_before + 1)
        message = mail.outbox[-1]
        self.assertEqual(message.subject, 'Vote now: A & B')
        self.assertEqual(message.alternatives, [])
        self.assertIn("Dear O'Brien & <Co>,", message.body)
        self.assertIn("Your voter ID: o'brien&co@example.com", message.body)
        self.assertIn('http://example.com/vote?a=1&b=2', message.body)
        for entity in ['&amp;', '&#x27;', '&lt;', '&quot;']:
            self.assertNotIn(entity, message.body)


class EmailOptOutViewTests(WebTest):
    """Test the opt-out/opt-in web views and templates"""
    allow_database_queries = True

    def test_optout_form_renders(self):
        """Test that opt-out form page renders correctly"""
        response = self.client.get('/optout/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Opt Out of Helios Emails')
        self.assertContains(response, 'Enter your email address to stop receiving all emails')
        self.assertContains(response, '<form class="prettyform" method="POST" action="">')
        self.assertContains(response, 'name="email"')

    def test_optin_form_renders(self):
        """Test that opt-in form page renders correctly"""
        response = self.client.get('/optin/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Opt Back Into Helios Emails')
        self.assertContains(response, 'Enter your email address to resume receiving emails')
        self.assertContains(response, '<form class="prettyform" method="POST" action="">')
        self.assertContains(response, 'name="email"')

    def test_optout_request_sends_email(self):
        """Test that opt-out request sends confirmation email"""
        with self.settings(DEFAULT_FROM_EMAIL='test@helios.org'):
            response = self.client.post('/optout/', {'email': 'test@example.com'})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, '/optout/success/')
            
            # Check that email was sent
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(mail.outbox[0].subject, 'Confirm your opt-out from Helios emails')
            self.assertIn('test@example.com', mail.outbox[0].to)
            self.assertIn('/optout/confirm/test@example.com/', mail.outbox[0].body)

    def test_optout_success_page_renders(self):
        """Test that opt-out success page renders correctly"""
        response = self.client.get('/optout/success/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Opt-Out Confirmation Sent')
        self.assertContains(response, 'We have sent you a confirmation email')

    def test_optout_confirm_with_valid_code(self):
        """Test opt-out confirmation with valid HMAC code"""
        # Set up session for CSRF token
        self.client.get('/')  # Initialize session

        email = 'test@example.com'
        code = utils.generate_email_confirmation_code(email, 'optout')

        # GET should show the confirmation form
        response = self.client.get(f'/optout/confirm/{email}/{code}/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Confirm Opt-Out')
        self.assertContains(response, email)
        self.assertContains(response, 'Please confirm that you want to opt out')
        self.assertContains(response, '<form class="prettyform" method="POST"')

        # Email should NOT be opted out yet
        self.assertFalse(models.EmailOptOut.is_opted_out(email))

        # POST should perform the opt-out
        response = self.client.post(f'/optout/confirm/{email}/{code}/', {
            'csrf_token': self.client.session.get('csrf_token', '')
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Successfully Opted Out')
        self.assertContains(response, email)

        # Now email should be opted out
        self.assertTrue(models.EmailOptOut.is_opted_out(email))

    def test_confirm_links_answer_head_without_acting(self):
        """Mail link scanners send HEAD on the emailed links; answer like GET, change nothing"""
        email = 'test@example.com'

        optout_code = utils.generate_email_confirmation_code(email, 'optout')
        response = self.client.head(f'/optout/confirm/{email}/{optout_code}/')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(models.EmailOptOut.is_opted_out(email))

        models.EmailOptOut.add_opt_out(email)
        optin_code = utils.generate_email_confirmation_code(email, 'optin')
        response = self.client.head(f'/optin/confirm/{email}/{optin_code}/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(models.EmailOptOut.is_opted_out(email))

        response = self.client.head(f'/optout/confirm/{email}/invalidcode/')
        self.assertEqual(response.status_code, 404)

    def test_optout_confirm_with_invalid_code(self):
        """Test opt-out confirmation with invalid HMAC code"""
        email = 'test@example.com'
        
        response = self.client.get(f'/optout/confirm/{email}/invalidcode/')
        self.assertEqual(response.status_code, 404)

    def test_optin_request_for_opted_out_email(self):
        """Test that opt-in request sends confirmation email for opted-out address"""
        email = 'test@example.com'
        models.EmailOptOut.add_opt_out(email)
        
        with self.settings(DEFAULT_FROM_EMAIL='test@helios.org'):
            response = self.client.post('/optin/', {'email': email})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, '/optin/success/')
            
            # Check that email was sent
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(mail.outbox[0].subject, 'Confirm your opt-in to Helios emails')
            self.assertIn(email, mail.outbox[0].to)
            self.assertIn(f'/optin/confirm/{email}/', mail.outbox[0].body)

    def test_optin_request_for_non_opted_out_email(self):
        """Test that opt-in request shows message for non-opted-out address"""
        email = 'test@example.com'

        response = self.client.post('/optin/', {'email': email})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Good News!')
        self.assertContains(response, f'The email address <strong>{email}</strong> is already receiving emails from Helios')

    def test_optin_confirm_with_valid_code(self):
        """Test opt-in confirmation with valid HMAC code"""
        # Set up session for CSRF token
        self.client.get('/')  # Initialize session

        email = 'test@example.com'
        models.EmailOptOut.add_opt_out(email)
        code = utils.generate_email_confirmation_code(email, 'optin')

        # GET should show the confirmation form
        response = self.client.get(f'/optin/confirm/{email}/{code}/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Confirm Opt-In')
        self.assertContains(response, email)
        self.assertContains(response, 'Please confirm that you want to resume receiving emails')
        self.assertContains(response, '<form class="prettyform" method="POST"')

        # Email should still be opted out
        self.assertTrue(models.EmailOptOut.is_opted_out(email))

        # POST should perform the opt-in
        response = self.client.post(f'/optin/confirm/{email}/{code}/', {
            'csrf_token': self.client.session.get('csrf_token', '')
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Successfully Opted Back In')
        self.assertContains(response, email)

        # Now email should no longer be opted out
        self.assertFalse(models.EmailOptOut.is_opted_out(email))


class VotersCSVDownloadTests(TestCase):
    """Test voter CSV download functionality"""
    fixtures = ['users.json']
    
    def setUp(self):
        self.admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-csv',
            name='Test CSV Election',
            description='Test Election for CSV Download',
            admin=self.admin)
        
        # Ensure the election has a UUID
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()
        
        # Add some voters
        self.voter1 = models.Voter(
            uuid=str(uuid.uuid4()),
            election=self.election,
            voter_email='voter1@example.com',
            voter_name='Voter One',
            voter_login_id='voter1'
        )
        self.voter1.save()
        
        self.voter2 = models.Voter(
            uuid=str(uuid.uuid4()),
            election=self.election,
            voter_email='voter2@example.com',
            voter_name='Voter Two',
            voter_login_id='voter2',
            vote_hash='test-hash-123',
            cast_at=datetime.datetime.now()
        )
        self.voter2.user = auth_models.User.objects.filter(user_type='google')[0]
        self.voter2.save()
        
    def test_csv_download_as_admin(self):
        """Test CSV download as admin shows all fields"""
        # Set session to simulate admin login - check that admin matches election admin
        self.assertEqual(self.election.admin, self.admin)
        
        # Set up the session properly
        session = self.client.session
        session['user'] = {
            'type': self.admin.user_type,
            'user_id': self.admin.user_id
        }
        session.save()
        
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/download-csv')
        
        self.assertEqual(response['Content-Type'], 'text/csv')
        self.assertIn('attachment; filename="voters_test-csv_', response['Content-Disposition'])
        
        # Check CSV content
        content = response.content.decode('utf-8')
        lines = content.strip().splitlines()
        headers = lines[0].split(',')
        
        # Admin should see all fields
        self.assertEqual(headers, ['Login', 'Email Address', 'Name', 'Voter Type', 'Smart Ballot Tracker', 'Vote Cast At'])
        
        # Check we have the right number of voters
        self.assertEqual(len(lines), 3)  # Header + 2 voters
    
    def test_csv_download_as_non_admin(self):
        """Test CSV download as non-admin shows limited fields"""
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/download-csv')
        
        self.assertEqual(response['Content-Type'], 'text/csv')
        
        # Check CSV content
        content = response.content.decode('utf-8')
        lines = content.strip().splitlines()
        headers = lines[0].split(',')
        
        # Non-admin should see limited fields
        self.assertEqual(headers, ['Name', 'Voter Type', 'Smart Ballot Tracker', 'Vote Cast At'])
        
    def test_csv_download_with_aliases(self):
        """Test CSV download with voter aliases enabled"""
        self.election.use_voter_aliases = True
        self.election.save()
        
        # Set aliases
        self.voter1.alias = 'Alias One'
        self.voter1.save()
        self.voter2.alias = 'Alias Two'
        self.voter2.save()
        
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/download-csv')
        
        content = response.content.decode('utf-8')
        lines = content.strip().split('\n')
        headers = [h.strip() for h in lines[0].split(',')]
        
        # With aliases, should show alias instead of name
        self.assertEqual(headers, ['Alias', 'Smart Ballot Tracker', 'Vote Cast At'])
        
    def test_csv_download_with_search(self):
        """Test CSV download with search filter"""
        # Set session to simulate admin login
        session = self.client.session
        session['user'] = {
            'type': self.admin.user_type,
            'user_id': self.admin.user_id
        }
        session.save()
        
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/download-csv?q=One')

        content = response.content.decode('utf-8')
        lines = content.strip().splitlines()
        # Should only have header + 1 voter
        self.assertEqual(len(lines), 2)


class ElectionLogCSVDownloadTests(TestCase):
    """Test election log CSV download functionality"""
    fixtures = ['users.json']

    def setUp(self):
        self.admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-log-csv',
            name='Test Log CSV Election',
            description='Test Election for Log CSV Download',
            admin=self.admin)

        # Ensure the election has a UUID
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()

        # Add some log entries
        self.election.append_log("Election created")
        self.election.append_log("Voter file added")
        self.election.append_log("Election frozen")

    def test_log_csv_download_as_admin(self):
        """Test log CSV download as admin returns correct data"""
        session = self.client.session
        session['user'] = {
            'type': self.admin.user_type,
            'user_id': self.admin.user_id
        }
        session.save()

        response = self.client.get(f'/helios/elections/{self.election.uuid}/log/download-csv')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/csv')
        self.assertIn('attachment; filename="election_log_test-log-csv_', response['Content-Disposition'])

        # Check CSV content
        content = response.content.decode('utf-8')
        lines = content.strip().splitlines()
        headers = lines[0].split(',')

        self.assertEqual(headers, ['Timestamp', 'Event'])
        # Header + 3 log entries
        self.assertEqual(len(lines), 4)
        # Check log entries are present (in chronological order)
        self.assertIn('Election created', lines[1])
        self.assertIn('Voter file added', lines[2])
        self.assertIn('Election frozen', lines[3])

    def test_log_csv_download_requires_admin(self):
        """Test log CSV download requires admin access"""
        response = self.client.get(f'/helios/elections/{self.election.uuid}/log/download-csv')
        # Should return 403 Forbidden for non-admin
        self.assertEqual(response.status_code, 403)


class ElectionMultipleAdminsModelTests(TestCase):
    """Test multiple administrators functionality at the model level"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.other_user = auth_models.User.objects.filter(user_type='facebook').first()
        self.election, _ = models.Election.get_or_create(
            short_name='test-multi-admin',
            name='Test Multi-Admin Election',
            description='Test Election for Multiple Admins',
            admin=self.admin
        )

    def test_election_has_admins_field(self):
        """Test that Election model has admins ManyToMany field"""
        self.assertTrue(hasattr(self.election, 'admins'))
        # Initially should be empty
        self.assertEqual(self.election.admins.count(), 0)

    def test_add_additional_admin(self):
        """Test adding an additional administrator"""
        self.election.admins.add(self.other_user)
        self.assertEqual(self.election.admins.count(), 1)
        self.assertIn(self.other_user, self.election.admins.all())

    def test_remove_additional_admin(self):
        """Test removing an additional administrator"""
        self.election.admins.add(self.other_user)
        self.assertEqual(self.election.admins.count(), 1)

        self.election.admins.remove(self.other_user)
        self.assertEqual(self.election.admins.count(), 0)

    def test_get_by_user_as_admin_includes_creator(self):
        """Test that get_by_user_as_admin returns elections for the creator"""
        elections = models.Election.get_by_user_as_admin(self.admin)
        self.assertIn(self.election, elections)

    def test_get_by_user_as_admin_includes_additional_admins(self):
        """Test that get_by_user_as_admin returns elections for additional admins"""
        # Before adding as admin, other_user shouldn't see the election
        elections = models.Election.get_by_user_as_admin(self.other_user)
        self.assertNotIn(self.election, elections)

        # After adding as admin, other_user should see the election
        self.election.admins.add(self.other_user)
        elections = models.Election.get_by_user_as_admin(self.other_user)
        self.assertIn(self.election, elections)

    def test_get_by_user_as_admin_no_duplicates(self):
        """Test that elections aren't duplicated if user is both creator and in admins"""
        # Add creator to admins list as well (edge case)
        self.election.admins.add(self.admin)

        elections = list(models.Election.get_by_user_as_admin(self.admin))
        # Should only appear once due to distinct()
        self.assertEqual(elections.count(self.election), 1)

    def test_get_by_user_as_admin_excludes_deleted(self):
        """Test that soft-deleted elections don't appear in get_by_user_as_admin"""
        # Verify election appears initially
        elections = models.Election.get_by_user_as_admin(self.admin)
        self.assertIn(self.election, elections)

        # Soft delete the election
        self.election.soft_delete()

        # Should no longer appear in admin list
        elections = models.Election.get_by_user_as_admin(self.admin)
        self.assertNotIn(self.election, elections)

        # Same for additional admins
        self.election.undelete()  # Restore first
        self.election.admins.add(self.other_user)
        elections = models.Election.get_by_user_as_admin(self.other_user)
        self.assertIn(self.election, elections)

        # Delete and verify other_user also doesn't see it
        self.election.soft_delete()
        elections = models.Election.get_by_user_as_admin(self.other_user)
        self.assertNotIn(self.election, elections)


class ElectionMultipleAdminsSecurityTests(TestCase):
    """Test multiple administrators authorization checks"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.other_user = auth_models.User.objects.filter(user_type='facebook').first()
        self.site_admin = auth_models.User.objects.filter(admin_p=True).first()
        self.election, _ = models.Election.get_or_create(
            short_name='test-admin-security',
            name='Test Admin Security Election',
            description='Test Election for Admin Security',
            admin=self.admin
        )

    def test_creator_can_admin_election(self):
        """Test that election creator can admin the election"""
        from helios.security import user_can_admin_election
        self.assertTrue(user_can_admin_election(self.admin, self.election))

    def test_additional_admin_can_admin_election(self):
        """Test that additional admin can admin the election"""
        from helios.security import user_can_admin_election

        # Before adding
        self.assertFalse(user_can_admin_election(self.other_user, self.election))

        # After adding
        self.election.admins.add(self.other_user)
        self.assertTrue(user_can_admin_election(self.other_user, self.election))

    def test_site_admin_can_admin_any_election(self):
        """Test that site admin can admin any election"""
        from helios.security import user_can_admin_election

        if self.site_admin:
            self.assertTrue(user_can_admin_election(self.site_admin, self.election))

    def test_random_user_cannot_admin_election(self):
        """Test that random user cannot admin election"""
        from helios.security import user_can_admin_election
        self.assertFalse(user_can_admin_election(self.other_user, self.election))

    def test_none_user_cannot_admin_election(self):
        """Test that None user cannot admin election"""
        from helios.security import user_can_admin_election
        self.assertFalse(user_can_admin_election(None, self.election))


class ElectionMultipleAdminsViewTests(WebTest):
    """Test multiple administrators view functionality"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.other_user = auth_models.User.objects.filter(user_type='facebook').first()
        self.election, _ = models.Election.get_or_create(
            short_name='test-admin-views',
            name='Test Admin Views Election',
            description='Test Election for Admin Views',
            admin=self.admin
        )
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()

    def setup_login(self, user=None):
        """Set up session for a user"""
        self.client.get("/")  # Initialize session
        session = self.client.session
        user = user or self.admin
        session['user'] = {'type': user.user_type, 'user_id': user.user_id}
        session.save()

    def test_admins_list_view_as_admin(self):
        """Test admins list view accessible to admin"""
        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/admins/')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Administrators')
        self.assertContains(response, self.admin.user_id)

    def test_admins_list_view_as_non_admin(self):
        """Test admins list view not accessible to non-admin"""
        self.setup_login(self.other_user)
        response = self.client.get(f'/helios/elections/{self.election.uuid}/admins/')
        self.assertStatusCode(response, 403)

    def test_admins_list_shows_additional_admins(self):
        """Test admins list shows additional administrators"""
        self.election.admins.add(self.other_user)
        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/admins/')
        self.assertContains(response, self.other_user.user_id)

    def test_add_admin_form_renders(self):
        """Test add admin form renders correctly"""
        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/admins/add')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Add Administrator')
        self.assertContains(response, 'name="email"')

    def test_add_admin_success(self):
        """Test successfully adding an administrator"""
        self.setup_login()
        response = self.client.post(f'/helios/elections/{self.election.uuid}/admins/add', {
            'email': self.other_user.user_id,
            'csrf_token': self.client.session['csrf_token']
        })
        self.assertRedirects(response, f'/helios/elections/{self.election.uuid}/admins/')

        # Verify admin was added
        self.assertTrue(self.election.admins.filter(pk=self.other_user.pk).exists())

    def test_add_admin_nonexistent_user(self):
        """Test adding nonexistent user as admin shows error"""
        self.setup_login()
        response = self.client.post(f'/helios/elections/{self.election.uuid}/admins/add', {
            'email': 'nonexistent@example.com',
            'csrf_token': self.client.session['csrf_token']
        })
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'No user found')

    def test_add_admin_already_creator(self):
        """Test adding election creator as admin shows error"""
        self.setup_login()
        response = self.client.post(f'/helios/elections/{self.election.uuid}/admins/add', {
            'email': self.admin.user_id,
            'csrf_token': self.client.session['csrf_token']
        })
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'already the election creator')

    def test_add_admin_already_admin(self):
        """Test adding existing admin shows error"""
        self.election.admins.add(self.other_user)
        self.setup_login()
        response = self.client.post(f'/helios/elections/{self.election.uuid}/admins/add', {
            'email': self.other_user.user_id,
            'csrf_token': self.client.session['csrf_token']
        })
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'already an administrator')

    def test_add_admin_multiple_users_same_email(self):
        """Test that multiple users with same email shows selection"""
        # Create another user with the same user_id but different user_type
        same_email = 'shared@example.com'
        user1 = auth_models.User.objects.create(
            user_type='google',
            user_id=same_email,
            name='Google User'
        )
        user2 = auth_models.User.objects.create(
            user_type='facebook',
            user_id=same_email,
            name='Facebook User'
        )

        self.setup_login()
        response = self.client.post(f'/helios/elections/{self.election.uuid}/admins/add', {
            'email': same_email,
            'csrf_token': self.client.session['csrf_token']
        })
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Multiple users were found')
        self.assertContains(response, 'google')
        self.assertContains(response, 'facebook')

    def test_add_admin_select_from_multiple(self):
        """Test selecting a specific user when multiple match"""
        same_email = 'shared2@example.com'
        user1 = auth_models.User.objects.create(
            user_type='google',
            user_id=same_email,
            name='Google User 2'
        )
        user2 = auth_models.User.objects.create(
            user_type='facebook',
            user_id=same_email,
            name='Facebook User 2'
        )

        self.setup_login()
        # Select the google user by email + auth_type
        response = self.client.post(f'/helios/elections/{self.election.uuid}/admins/add', {
            'email': same_email,
            'auth_type': 'google',
            'csrf_token': self.client.session['csrf_token']
        })
        self.assertRedirects(response, f'/helios/elections/{self.election.uuid}/admins/')

        # Verify only the google user was added
        self.assertTrue(self.election.admins.filter(pk=user1.pk).exists())
        self.assertFalse(self.election.admins.filter(pk=user2.pk).exists())

    def test_remove_admin_form_renders(self):
        """Test remove admin confirmation form renders"""
        self.election.admins.add(self.other_user)
        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/admins/remove?email={self.other_user.user_id}&user_type={self.other_user.user_type}')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Remove Administrator')
        self.assertContains(response, self.other_user.user_id)

    def test_remove_admin_success(self):
        """Test successfully removing an administrator"""
        self.election.admins.add(self.other_user)
        self.setup_login()
        response = self.client.post(f'/helios/elections/{self.election.uuid}/admins/remove', {
            'email': self.other_user.user_id,
            'user_type': self.other_user.user_type,
            'csrf_token': self.client.session['csrf_token']
        })
        self.assertRedirects(response, f'/helios/elections/{self.election.uuid}/admins/')

        # Verify admin was removed
        self.assertFalse(self.election.admins.filter(pk=self.other_user.pk).exists())

    def test_remove_creator_forbidden(self):
        """Test that election creator cannot be removed"""
        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/admins/remove?email={self.admin.user_id}&user_type={self.admin.user_type}')
        self.assertStatusCode(response, 403)

    def test_remove_self_forbidden(self):
        """Test that an administrator cannot remove themselves"""
        # Add other_user as admin
        self.election.admins.add(self.other_user)
        # Login as other_user
        self.setup_login(self.other_user)
        # Try to remove self
        response = self.client.get(f'/helios/elections/{self.election.uuid}/admins/remove?email={self.other_user.user_id}&user_type={self.other_user.user_type}')
        self.assertStatusCode(response, 403)

    def test_admins_list_hides_remove_link_for_self(self):
        """Test that admins list doesn't show remove link for current user"""
        self.election.admins.add(self.other_user)
        self.setup_login(self.other_user)
        response = self.client.get(f'/helios/elections/{self.election.uuid}/admins/')
        self.assertContains(response, '(you)')
        # The remove link should not appear for themselves
        self.assertNotContains(response, f'email={self.other_user.user_id}&amp;user_type={self.other_user.user_type}')

    def test_additional_admin_can_access_admin_views(self):
        """Test that additional admin can access election admin views"""
        self.election.admins.add(self.other_user)
        self.setup_login(self.other_user)

        # Should be able to access the admins list
        response = self.client.get(f'/helios/elections/{self.election.uuid}/admins/')
        self.assertStatusCode(response, 200)

    def test_election_view_shows_admins_link_for_admin(self):
        """Test that election view shows administrators link for admins"""
        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/view')
        self.assertContains(response, 'administrators')


class VoterEmailCutoffTests(TestCase):
    """Test voter email cutoff functionality"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-email-cutoff',
            name='Test Email Cutoff Election',
            description='Test Election for Email Cutoff',
            admin=self.user
        )

    def test_can_send_emails_no_tally(self):
        """Test that emails can be sent when election hasn't been tallied"""
        can_send, reason = self.election.can_send_voter_emails()
        self.assertTrue(can_send)
        self.assertIsNone(reason)

    def test_can_send_emails_recent_tally(self):
        """Test that emails can be sent when tally is recent (within cutoff)"""
        # Set tallying_finished_at to 1 week ago
        self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=1)
        self.election.save()

        can_send, reason = self.election.can_send_voter_emails()
        self.assertTrue(can_send)
        self.assertIsNone(reason)

    def test_cannot_send_emails_old_tally(self):
        """Test that emails cannot be sent when tally is beyond cutoff"""
        # Set tallying_finished_at to 4 weeks ago (default cutoff is 3 weeks)
        self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=4)
        self.election.save()

        can_send, reason = self.election.can_send_voter_emails()
        self.assertFalse(can_send)
        self.assertIsNotNone(reason)
        self.assertIn('3 weeks', reason)

    def test_reason_message_format(self):
        """Test that reason message is properly formatted"""
        # Set tallying_finished_at to 4 weeks ago
        self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=4)
        self.election.save()

        can_send, reason = self.election.can_send_voter_emails()
        self.assertFalse(can_send)
        self.assertEqual(reason, "Election was tallied more than 3 weeks ago")

    def test_cutoff_respects_settings(self):
        """Test that cutoff respects HELIOS_VOTER_EMAIL_CUTOFF_WEEKS setting"""
        # Temporarily override the setting
        with self.settings(HELIOS_VOTER_EMAIL_CUTOFF_WEEKS=2):
            # Set tallying_finished_at to 2.5 weeks ago
            self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=2, days=3)
            self.election.save()

            can_send, reason = self.election.can_send_voter_emails()
            self.assertFalse(can_send)
            self.assertIn('2 weeks', reason)

    def test_singular_week_in_reason(self):
        """Test that reason uses singular 'week' when cutoff is 1"""
        with self.settings(HELIOS_VOTER_EMAIL_CUTOFF_WEEKS=1):
            # Set tallying_finished_at to 2 weeks ago
            self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=2)
            self.election.save()

            can_send, reason = self.election.can_send_voter_emails()
            self.assertFalse(can_send)
            self.assertEqual(reason, "Election was tallied more than 1 week ago")


class PrivateElectionLoginTests(WebTest):
    """A private election's login page offers every way its voters can log in."""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.google_voter_user = auth_models.User.objects.create(
            user_type='google', user_id='voter@example.com', name='Google Voter', info={'email': 'voter@example.com'})
        self.election, _ = models.Election.get_or_create(
            short_name='test-private-login',
            name='Test Private Login',
            description='Private election',
            admin=self.admin,
            private_p=True
        )
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()
        self.election.questions = [{"answer_urls": [None, None], "answers": ["Yes", "No"], "choice_type": "approval", "max": 1, "min": 0, "question": "Test?", "result_type": "absolute", "short_name": "Test?", "tally_type": "homomorphic"}]
        self.election.generate_trustee(views.ELGAMAL_PARAMS)
        models.Voter.register_user_in_election(self.google_voter_user, self.election)

    def _add_password_voter(self):
        voter = models.Voter(uuid=str(uuid.uuid4()), election=self.election, voter_login_id='pw-voter',
                             voter_name='Password Voter', voter_email='pw@example.com')
        voter.generate_password()
        voter.save()

    def _login_page(self):
        response = self.client.get(f'/helios/elections/{self.election.uuid}/view')
        self.assertRedirects(response, f'/helios/elections/{self.election.uuid}/password_voter_login?' +
                             urlencode({'return_url': f'/helios/elections/{self.election.uuid}/view'}))
        return self.client.get(response['location'])

    def test_google_only_election_offers_google_login(self):
        self.election.freeze()

        response = self._login_page()
        self.assertContains(response, '/auth/start/google?return_url=/helios/elections/%s/view' % self.election.uuid)
        self.assertNotContains(response, 'name="password"')

    def test_mixed_election_offers_password_and_google_login(self):
        self._add_password_voter()
        self.election.freeze()

        response = self._login_page()
        self.assertContains(response, 'name="password"')
        self.assertContains(response, '/auth/start/google?return_url=')

    def test_password_only_election_offers_only_password_login(self):
        models.Voter.objects.filter(election=self.election).delete()
        self._add_password_voter()
        self.election.freeze()

        response = self._login_page()
        self.assertContains(response, 'name="password"')
        self.assertNotContains(response, '/auth/start/')

    def test_google_voter_can_view_after_logging_in(self):
        self.election.freeze()

        self.client.get('/')
        session = self.client.session
        session['user'] = {'type': 'google', 'user_id': 'voter@example.com'}
        session.save()

        response = self.client.get(f'/helios/elections/{self.election.uuid}/view')
        self.assertStatusCode(response, 200)

    def test_logged_in_non_voter_is_told_so(self):
        self.election.freeze()
        outsider = auth_models.User.objects.create(
            user_type='google', user_id='outsider@example.com', name='Outsider', info={'email': 'outsider@example.com'})

        self.client.get('/')
        session = self.client.session
        session['user'] = {'type': 'google', 'user_id': outsider.user_id}
        session.save()

        response = self._login_page()
        self.assertContains(response, 'which is not a voter in this election')


    def _log_in(self, user_type, user_id):
        self.client.get('/')
        session = self.client.session
        session['user'] = {'type': user_type, 'user_id': user_id}
        session.save()

    def test_password_voter_added_after_freeze_is_offered_password_login(self):
        self.election.freeze()
        self._add_password_voter()

        response = self._login_page()
        self.assertContains(response, 'name="password"')
        self.assertContains(response, '/auth/start/google?return_url=')

    def test_google_voter_added_after_freeze_is_offered_google_login(self):
        models.Voter.objects.filter(election=self.election).delete()
        self._add_password_voter()
        self.election.freeze()
        models.Voter.register_user_in_election(self.google_voter_user, self.election)

        response = self._login_page()
        self.assertContains(response, 'name="password"')
        self.assertContains(response, '/auth/start/google?return_url=')

    def test_freeze_does_not_store_login_systems(self):
        self.election.freeze()
        self.assertIsNone(models.Election.objects.get(uuid=self.election.uuid).eligibility)

    def test_default_auth_system_does_not_hide_election_login(self):
        from unittest.mock import patch
        self.election.freeze()

        with patch('helios_auth.views.DEFAULT_AUTH_SYSTEM', 'facebook'):
            response = self._login_page()
            self.assertContains(response, '/auth/start/google?return_url=')
            self.assertNotContains(response, '/auth/start/facebook')

            # the site-wide login box still uses the default
            home = self.client.get('/')
            self.assertContains(home, '/auth/start/facebook?return_url=/')
            self.assertNotContains(home, '/auth/start/google')

    def test_login_link_keeps_return_url_query(self):
        self.election.freeze()

        response = self.client.get(f'/helios/elections/{self.election.uuid}/view?a=1&b=2')
        response = self.client.get(response['location'])
        self.assertContains(
            response, f'/auth/start/google?return_url=/helios/elections/{self.election.uuid}/view%3Fa%3D1%26b%3D2')

    def test_cast_confirm_offers_login_for_voters_added_after_freeze(self):
        self.election.private_p = False
        self.election.save()
        self.election.freeze()
        self._add_password_voter()

        session = self.client.session
        session['encrypted_vote'] = '{}'
        session.save()

        response = self.client.get(f'/helios/elections/{self.election.uuid}/cast_confirm')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'name="password"')
        self.assertContains(response, '/auth/start/google?return_url=')

    def test_cast_confirm_with_unparseable_vote(self):
        # a ballot cut off or corrupted on its way from the booth used to 500;
        # it is dropped with a 400 so the voter can vote again
        self.election.freeze()
        self._add_password_voter()
        voter = models.Voter.objects.get(election=self.election, voter_login_id='pw-voter')

        session = self.client.session
        session['CURRENT_VOTER_ID'] = voter.id
        session['encrypted_vote'] = '{"answers": [{"choices" "truncated'
        session.save()

        response = self.client.get(f'/helios/elections/{self.election.uuid}/cast_confirm')
        self.assertStatusCode(response, 400)
        self.assertIn(b'vote again', response.content)
        self.assertNotIn('encrypted_vote', self.client.session)
        self.assertEqual(models.CastVote.objects.filter(voter=voter).count(), 0)

    def test_eligibility_cannot_change_after_freeze(self):
        self.election.private_p = False
        self.election.save()
        self.election.freeze()
        self._log_in('google', self.admin.user_id)

        response = self.client.post(f'/helios/elections/{self.election.uuid}/voters/eligibility',
                                    {'csrf_token': self.client.session.get('csrf_token', ''), 'eligibility': 'openreg'})
        self.assertStatusCode(response, 403)
        self.assertFalse(models.Election.objects.get(uuid=self.election.uuid).openreg)

    def test_voter_auth_systems(self):
        # closed registration: the current voters' systems only
        self.assertEqual(self.election.voter_auth_systems(), ['google'])
        self._add_password_voter()
        self.assertEqual(self.election.voter_auth_systems(), ['password', 'google'])

        models.Voter.objects.filter(election=self.election).delete()
        self.assertEqual(self.election.voter_auth_systems(), [])

        # open registration: every enabled system but password, plus the voters' systems
        self.election.openreg = True
        expected = [s for s in settings.AUTH_ENABLED_SYSTEMS if s != 'password']
        self.assertEqual(self.election.voter_auth_systems(), expected)
        self._add_password_voter()
        self.assertEqual(self.election.voter_auth_systems(), settings.AUTH_ENABLED_SYSTEMS)

        # open registration limited to a group: that group's system, plus the voters' systems
        self.election.eligibility = [{'auth_system': 'facebook', 'constraint': [{'group': {'id': '1', 'name': 'G'}}]}]
        models.Voter.register_user_in_election(self.google_voter_user, self.election)
        self.assertEqual(self.election.voter_auth_systems(), ['password', 'google', 'facebook'])

class VoterEmailCutoffViewTests(WebTest):
    """Test voter email cutoff in views"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-email-view',
            name='Test Email View Election',
            description='Test Election for Email Views',
            admin=self.user
        )
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()

        # Freeze the election so we can access email views
        self.election.questions = [{"answer_urls": [None, None], "answers": ["Yes", "No"], "choice_type": "approval", "max": 1, "min": 0, "question": "Test?", "result_type": "absolute", "short_name": "Test?", "tally_type": "homomorphic"}]
        self.election.generate_trustee(views.ELGAMAL_PARAMS)
        self.election.openreg = True
        self.election.freeze()

        # Add at least one voter so email view templates can access voter_type
        self.voter = models.Voter.objects.create(
            uuid=str(uuid.uuid4()),
            election=self.election,
            voter_email='test@example.com',
            voter_name='Test Voter'
        )

    def setup_login(self):
        """Set up session for admin login"""
        self.client.get("/")  # Initialize session
        session = self.client.session
        session['user'] = {'type': self.user.user_type, 'user_id': self.user.user_id}
        session.save()

    def test_voters_email_accessible_when_no_tally(self):
        """Test that voters email page is accessible when election not tallied"""
        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/email')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Email')

    def test_voters_email_accessible_with_no_voters(self):
        """An election with no voters yet used to 500 building the preview (IndexError)"""
        self.voter.delete()
        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/email')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Email')

    def test_voters_email_preview_is_escaped(self):
        """The plain-text preview is shown escaped, placeholders and all"""
        self.election.name = 'Board <b>election</b>'
        self.election.save()

        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/email')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Subject: &lt;SUBJECT&gt;')
        self.assertContains(response, '&lt;BODY&gt;')
        self.assertContains(response, 'Board &lt;b&gt;election&lt;/b&gt;')
        self.assertNotContains(response, '<b>election</b>')

    def test_voters_email_rejects_pasted_preview(self):
        """Pasting the preview into the form would send its placeholders to voters (#500)"""
        self.setup_login()
        response = self.client.post(f'/helios/elections/{self.election.uuid}/voters/email', {
            'csrf_token': self.client.session['csrf_token'],
            'subject': 'Vote now <SUBJECT>',
            'body': 'Dear <VOTER_NAME>,\n\nYour tracker: <SMART_TRACKER>',
            'send_to': 'all'
        })
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Remove &lt;SUBJECT&gt;')
        self.assertContains(response, 'Remove &lt;VOTER_NAME&gt;, &lt;SMART_TRACKER&gt;')

    def test_voters_email_accepts_custom_message(self):
        self.setup_login()
        with mock.patch('helios.views.tasks.voters_email') as voters_email:
            response = self.client.post(f'/helios/elections/{self.election.uuid}/voters/email', {
                'csrf_token': self.client.session['csrf_token'],
                'subject': 'Vote now',
                'body': 'Polls close <b>Friday</b>.',
                'send_to': 'all'
            })
        self.assertRedirects(response, f'/helios/elections/{self.election.uuid}/view')
        self.assertEqual(voters_email.enqueue.call_args.kwargs['extra_vars']['custom_message'], 'Polls close <b>Friday</b>.')

    def test_voters_email_accessible_when_recent_tally(self):
        """Test that voters email page is accessible when tally is recent"""
        self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=1)
        self.election.save()

        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/email')
        self.assertStatusCode(response, 200)

    def test_voters_email_redirects_when_old_tally(self):
        """Test that voters email page redirects when tally is beyond cutoff"""
        self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=4)
        self.election.save()

        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/email')
        self.assertRedirects(response, f'/helios/elections/{self.election.uuid}/view')

    def test_voters_email_post_blocked_when_old_tally(self):
        """Test that posting to voters email is blocked when tally is old"""
        self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=4)
        self.election.save()

        self.setup_login()
        response = self.client.post(f'/helios/elections/{self.election.uuid}/voters/email', {
            'csrf_token': self.client.session['csrf_token'],
            'subject': 'Test',
            'body': 'Test message',
            'send_to': 'all'
        })
        self.assertRedirects(response, f'/helios/elections/{self.election.uuid}/view')

    def test_voters_list_shows_email_button_when_enabled(self):
        """Test that voters list shows enabled email button when allowed"""
        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/list')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'email voters')
        # Should have a link, not a disabled button
        self.assertContains(response, 'href')

    def test_voters_list_shows_disabled_button_when_old_tally(self):
        """Test that voters list shows disabled button with reason when blocked"""
        self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=4)
        self.election.save()

        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/list')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'email voters')
        self.assertContains(response, 'disabled')
        self.assertContains(response, '3 weeks ago')

    def test_voters_list_passes_email_availability_to_template(self):
        """Test that voters_list view passes email availability info to template"""
        self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=4)
        self.election.save()

        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/list')

        # Check that the response context includes the necessary variables
        # Note: We can't directly access response.context in WebTest,
        # but we can verify the rendered output
        self.assertContains(response, 'disabled')
        self.assertContains(response, 'Election was tallied more than')

    def test_individual_voter_email_link_disabled_when_old_tally(self):
        """Test that individual voter email links are disabled when blocked"""
        # Add a voter
        models.Voter.objects.create(
            uuid=str(uuid.uuid4()),
            election=self.election,
            voter_email='test@example.com',
            voter_name='Test Voter',
            voter_login_id='test'
        )

        self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=4)
        self.election.save()

        self.setup_login()
        response = self.client.get(f'/helios/elections/{self.election.uuid}/voters/list')

        # Should have disabled span instead of link
        self.assertContains(response, 'opacity: 0.5')
        self.assertContains(response, 'cursor: not-allowed')


class DateTimeLocalWidgetTests(TestCase):
    """Unit tests for DateTimeLocalWidget"""

    def setUp(self):
        from helios.widgets import DateTimeLocalWidget
        self.widget = DateTimeLocalWidget()

    def test_widget_initialization(self):
        """Test that widget initializes with correct default attributes"""
        self.assertEqual(self.widget.attrs['type'], 'datetime-local')
        self.assertEqual(self.widget.attrs['class'], 'helios-datetime-input')
        self.assertEqual(self.widget.attrs['placeholder'], 'YYYY-MM-DDTHH:MM')

    def test_widget_custom_attrs(self):
        """Test that custom attributes are merged with defaults"""
        from helios.widgets import DateTimeLocalWidget
        widget = DateTimeLocalWidget(attrs={'id': 'custom-id', 'class': 'custom-class'})
        self.assertEqual(widget.attrs['id'], 'custom-id')
        self.assertEqual(widget.attrs['class'], 'custom-class')
        self.assertEqual(widget.attrs['type'], 'datetime-local')

    def test_render_with_none_value(self):
        """Test rendering with None value"""
        html = self.widget.render('test_field', None)
        self.assertIn('type="datetime-local"', html)
        self.assertIn('name="test_field"', html)
        self.assertIn('class="helios-datetime-input"', html)
        self.assertIn('placeholder="YYYY-MM-DDTHH:MM"', html)
        self.assertNotIn('value=', html)

    def test_render_with_empty_string(self):
        """Test rendering with empty string value"""
        html = self.widget.render('test_field', '')
        self.assertIn('type="datetime-local"', html)
        self.assertIn('name="test_field"', html)
        self.assertNotIn('value=', html)

    def test_render_with_datetime_value(self):
        """Test rendering with a datetime object"""
        test_datetime = datetime.datetime(2026, 1, 15, 14, 30)
        html = self.widget.render('test_field', test_datetime)
        self.assertIn('type="datetime-local"', html)
        self.assertIn('name="test_field"', html)
        self.assertIn('value="2026-01-15T14:30"', html)

    def test_render_datetime_formatting(self):
        """Test that datetime is formatted correctly for datetime-local input"""
        test_datetime = datetime.datetime(2026, 12, 31, 23, 59)
        html = self.widget.render('voting_starts_at', test_datetime)
        # Should format as YYYY-MM-DDTHH:MM
        self.assertIn('value="2026-12-31T23:59"', html)
        # Should not have seconds
        self.assertNotIn('23:59:00', html)

    def test_render_output_is_safe(self):
        """Test that render output is marked as safe HTML"""
        from django.utils.safestring import SafeString
        html = self.widget.render('test_field', None)
        self.assertIsInstance(html, SafeString)

    def test_value_from_datadict_with_value(self):
        """Test extracting value from form data"""
        data = {'voting_starts_at': '2026-01-15T14:30'}
        value = self.widget.value_from_datadict(data, {}, 'voting_starts_at')
        self.assertEqual(value, '2026-01-15T14:30')

    def test_value_from_datadict_with_empty(self):
        """Test extracting empty value from form data"""
        data = {'voting_starts_at': ''}
        value = self.widget.value_from_datadict(data, {}, 'voting_starts_at')
        self.assertEqual(value, '')

    def test_value_from_datadict_with_missing_field(self):
        """Test extracting value when field is missing from data"""
        data = {}
        value = self.widget.value_from_datadict(data, {}, 'voting_starts_at')
        self.assertIsNone(value)

    def test_media_class_includes_css(self):
        """Test that Media class includes the CSS file"""
        self.assertIn('helios/datetime-local.css', self.widget.media._css['all'])

    def test_render_includes_all_required_attributes(self):
        """Test that rendered HTML includes all required attributes"""
        test_datetime = datetime.datetime(2026, 6, 15, 10, 0)
        html = self.widget.render('election_date', test_datetime)

        # Check all required attributes are present
        self.assertIn('type="datetime-local"', html)
        self.assertIn('name="election_date"', html)
        self.assertIn('class="helios-datetime-input"', html)
        self.assertIn('placeholder="YYYY-MM-DDTHH:MM"', html)
        self.assertIn('value="2026-06-15T10:00"', html)

    def test_render_handles_midnight(self):
        """Test rendering datetime at midnight"""
        test_datetime = datetime.datetime(2026, 1, 1, 0, 0)
        html = self.widget.render('test_field', test_datetime)
        self.assertIn('value="2026-01-01T00:00"', html)

    def test_render_handles_single_digit_hours_and_minutes(self):
        """Test that single-digit hours and minutes are zero-padded"""
        test_datetime = datetime.datetime(2026, 1, 5, 9, 5)
        html = self.widget.render('test_field', test_datetime)
        # Should be zero-padded
        self.assertIn('value="2026-01-05T09:05"', html)


class DateTimeLocalFieldTests(TestCase):
    """Unit tests for DateTimeLocalField"""

    def setUp(self):
        from helios.fields import DateTimeLocalField
        self.field = DateTimeLocalField(required=False)

    def test_field_uses_correct_widget(self):
        """Test that field uses DateTimeLocalWidget"""
        from helios.widgets import DateTimeLocalWidget
        self.assertIsInstance(self.field.widget, DateTimeLocalWidget)

    def test_field_accepts_datetime_local_format(self):
        """Test that field accepts datetime-local format input"""
        value = self.field.clean('2026-01-15T14:30')
        self.assertEqual(value.year, 2026)
        self.assertEqual(value.month, 1)
        self.assertEqual(value.day, 15)
        self.assertEqual(value.hour, 14)
        self.assertEqual(value.minute, 30)

    def test_field_accepts_datetime_local_format_with_seconds(self):
        """Test that field accepts datetime-local format with seconds"""
        value = self.field.clean('2026-01-15T14:30:45')
        self.assertEqual(value.year, 2026)
        self.assertEqual(value.second, 45)

    def test_field_accepts_empty_value_when_not_required(self):
        """Test that field accepts empty value when not required"""
        value = self.field.clean('')
        self.assertIsNone(value)

    def test_field_rejects_invalid_format(self):
        """Test that field rejects completely invalid datetime format"""
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.field.clean('not-a-date')

    def test_field_has_correct_input_formats(self):
        """Test that field has correct input formats defined"""
        self.assertIn('%Y-%m-%dT%H:%M', self.field.input_formats)
        self.assertIn('%Y-%m-%dT%H:%M:%S', self.field.input_formats)


class PasswordResendTests(WebTest):
    """Test password resend feature for voters"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-password-resend',
            name='Test Password Resend Election',
            description='Test Election for Password Resend',
            admin=self.user
        )
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()

        # Freeze the election so voters can use password resend
        self.election.questions = [{"answer_urls": [None, None], "answers": ["Yes", "No"], "choice_type": "approval", "max": 1, "min": 0, "question": "Test?", "result_type": "absolute", "short_name": "Test?", "tally_type": "homomorphic"}]
        self.election.generate_trustee(views.ELGAMAL_PARAMS)
        self.election.openreg = True
        self.election.freeze()

        # Create a password voter
        self.voter = models.Voter.objects.create(
            uuid=str(uuid.uuid4()),
            election=self.election,
            voter_email='voter@example.com',
            voter_name='Test Voter',
            voter_login_id='testvoter'
        )
        self.voter.generate_password()
        self.voter.save()

    def get_resend_url(self):
        return f'/helios/elections/{self.election.uuid}/password_voter_resend'

    def test_get_shows_form(self):
        """Test that GET request shows the resend form"""
        response = self.client.get(self.get_resend_url())
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Voter ID')
        self.assertContains(response, 'Resend')

    def test_post_valid_voter_shows_success_and_sends_email(self):
        """Test that POST with valid voter ID shows success message and sends email"""
        # First get to set up session/csrf
        self.client.get(self.get_resend_url())
        csrf_token = self.client.session.get('csrf_token', '')

        num_messages_before = len(mail.outbox)

        response = self.client.post(self.get_resend_url(), {
            'csrf_token': csrf_token,
            'voter_id': 'testvoter'
        })
        run_queued_tasks()
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'email with your voting credentials has been sent')

        # Check that an email was queued
        self.assertEqual(len(mail.outbox), num_messages_before + 1)
        email_message = mail.outbox[-1]
        # Email 'to' field may include name like '"Test Voter" <voter@example.com>'
        self.assertTrue(any('voter@example.com' in recipient for recipient in email_message.to))
        self.assertIn('credentials', email_message.subject.lower())
        self.assertIn(self.voter.voter_login_id, email_message.body)
        self.assertIn(self.voter.voter_password, email_message.body)

    def test_post_invalid_voter_still_shows_success_but_no_email(self):
        """Test that POST with invalid voter ID still shows success but sends no email"""
        self.client.get(self.get_resend_url())
        csrf_token = self.client.session.get('csrf_token', '')

        num_messages_before = len(mail.outbox)

        response = self.client.post(self.get_resend_url(), {
            'csrf_token': csrf_token,
            'voter_id': 'nonexistent_voter'
        })
        run_queued_tasks()
        self.assertStatusCode(response, 200)
        # Should still show success message to prevent enumeration attacks
        self.assertContains(response, 'email with your voting credentials has been sent')

        # But no email should have been sent
        self.assertEqual(len(mail.outbox), num_messages_before)

    def test_post_empty_voter_id_shows_error(self):
        """Test that POST with empty voter ID shows error"""
        self.client.get(self.get_resend_url())
        csrf_token = self.client.session.get('csrf_token', '')

        response = self.client.post(self.get_resend_url(), {
            'csrf_token': csrf_token,
            'voter_id': ''
        })
        run_queued_tasks()
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'valid voter ID')

    def test_resend_blocked_when_election_too_old(self):
        """Test that password resend is blocked when election tally is too old"""
        self.election.tallying_finished_at = datetime.datetime.utcnow() - datetime.timedelta(weeks=4)
        self.election.save()

        response = self.client.get(self.get_resend_url())
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'weeks ago')

    def test_link_appears_on_cast_confirm_page(self):
        """Test that resend link appears on cast confirm password template"""
        # We need to check the template content includes the resend link
        # This is more of an integration test - check the template file
        from django.template.loader import get_template
        template = get_template('_castconfirm_password.html')
        template_source = template.template.source
        self.assertIn('password-voter-resend', template_source)
        self.assertIn('target="_blank"', template_source)

    def test_voter_without_email_does_not_send_email(self):
        """Test that voter without email address doesn't cause an error and no email is sent"""
        # Create voter without email
        voter_no_email = models.Voter.objects.create(
            uuid=str(uuid.uuid4()),
            election=self.election,
            voter_name='No Email Voter',
            voter_login_id='noemailvoter'
        )
        voter_no_email.generate_password()
        voter_no_email.save()

        self.client.get(self.get_resend_url())
        csrf_token = self.client.session.get('csrf_token', '')

        num_messages_before = len(mail.outbox)

        response = self.client.post(self.get_resend_url(), {
            'csrf_token': csrf_token,
            'voter_id': 'noemailvoter'
        })
        run_queued_tasks()
        # Should still show success (doesn't reveal that email is missing)
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'email with your voting credentials has been sent')

        # But no email should have been sent since voter has no email
        self.assertEqual(len(mail.outbox), num_messages_before)


class ComputeTallyTests(TestCase):
    """
    compute_tally must give the same encrypted tally whether voters are loaded
    all at once or streamed from the database, and must stream them
    """
    fixtures = ['users.json']
    allow_database_queries = True

    QUESTIONS = [
        {"answer_urls": [None, None, None], "answers": ["a", "b", "c"], "choice_type": "approval", "max": 2, "min": 0,
         "question": "q1?", "result_type": "absolute", "short_name": "q1", "tally_type": "homomorphic"},
        {"answer_urls": [None, None], "answers": ["yes", "no"], "choice_type": "approval", "max": 1, "min": 1,
         "question": "q2?", "result_type": "absolute", "short_name": "q2", "tally_type": "homomorphic"},
    ]
    ANSWERS = [[[0, 1], [0]], [[2], [1]], [[], [0]], [[1, 2], [1]], [[0], [0]]]

    def setUp(self):
        user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-compute-tally', name='Test Compute Tally',
            description='Test Compute Tally', admin=user)
        self.election.questions = self.QUESTIONS
        self.election.generate_trustee(views.ELGAMAL_PARAMS)
        self.election.openreg = True
        self.election.freeze()

        for i, answers in enumerate(self.ANSWERS):
            voter = models.Voter.objects.create(
                uuid=str(uuid.uuid4()), election=self.election, voter_email='v%d@example.com' % i,
                voter_name='Voter %d' % i, voter_login_id='voter%d' % i)
            voter.vote = homomorphic.EncryptedVote.fromElectionAndAnswers(self.election, answers)
            voter.vote_hash = 'hash-%d' % i
            voter.save()

        # a voter who has not voted must not be tallied
        models.Voter.objects.create(
            uuid=str(uuid.uuid4()), election=self.election, voter_email='none@example.com',
            voter_name='No Vote', voter_login_id='novote')

    def tally_ciphertexts(self, tally):
        return [[(c.alpha, c.beta) for c in question] for question in tally.tally]

    def test_compute_tally_matches_loading_all_voters(self):
        # reference: the tally computed by loading every voter into memory first
        expected = self.election.init_tally()
        for voter in list(self.election.voter_set.exclude(vote=None)):
            expected.add_vote(voter.vote, verify_p=False)

        self.election.compute_tally()
        self.election.refresh_from_db()

        self.assertEqual(self.election.encrypted_tally.num_tallied, len(self.ANSWERS))
        self.assertEqual(self.election.encrypted_tally.num_tallied, expected.num_tallied)
        self.assertEqual(self.tally_ciphertexts(self.election.encrypted_tally), self.tally_ciphertexts(expected))

    def test_compute_tally_streams_voters(self):
        # iterator() keeps Django from caching every voter (and ballot) in memory
        original = models.models.QuerySet.iterator
        with mock.patch.object(models.models.QuerySet, 'iterator', autospec=True, side_effect=original) as iterator:
            self.election.compute_tally()

        self.assertTrue(iterator.called)
        self.assertTrue(all('chunk_size' in call.kwargs for call in iterator.call_args_list))


class PendingVotesTests(TestCase):
    """Tests for pending votes detection and tabulation blocking"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-pending-votes',
            name='Test Pending Votes Election',
            description='Test Election for Pending Votes',
            admin=self.user
        )
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()

        self.election.questions = [{"answer_urls": [None, None], "answers": ["Yes", "No"], "choice_type": "approval", "max": 1, "min": 0, "question": "Test?", "result_type": "absolute", "short_name": "Test?", "tally_type": "homomorphic"}]
        self.election.generate_trustee(views.ELGAMAL_PARAMS)
        self.election.openreg = True
        self.election.freeze()

        self.voter = models.Voter.objects.create(
            uuid=str(uuid.uuid4()),
            election=self.election,
            voter_email='voter@example.com',
            voter_name='Test Voter',
            voter_login_id='testvoter'
        )

    def _create_cast_vote(self, verified=False, invalidated=False, quarantined=False):
        """Helper to create a CastVote with specified state"""
        cast_vote = models.CastVote(
            voter=self.voter,
            vote_hash='fakehash' + str(uuid.uuid4())[:8],
            quarantined_p=quarantined
        )
        cast_vote.save()
        if verified:
            cast_vote.verified_at = datetime.datetime.utcnow()
            cast_vote.save()
        elif invalidated:
            cast_vote.invalidated_at = datetime.datetime.utcnow()
            cast_vote.save()
        return cast_vote

    def test_num_pending_votes_counts_correctly(self):
        """Test that num_pending_votes only counts unverified, non-quarantined votes"""
        self.assertEqual(self.election.num_pending_votes, 0)

        # These should NOT be counted as pending
        self._create_cast_vote(verified=True)
        self._create_cast_vote(invalidated=True)
        self._create_cast_vote(quarantined=True)
        self.assertEqual(self.election.num_pending_votes, 0)

        # These SHOULD be counted as pending
        self._create_cast_vote()
        self._create_cast_vote()
        self.assertEqual(self.election.num_pending_votes, 2)

    def test_compute_tally_blocked_with_pending_votes(self):
        """Test that tally is blocked when there are pending votes"""
        # Create a verified vote so election has cast votes
        verified = self._create_cast_vote(verified=True)
        self.voter.vote_hash = verified.vote_hash
        self.voter.cast_at = verified.cast_at
        self.voter.save()

        # Create a pending vote
        self._create_cast_vote()

        # Set up admin session
        session = self.client.session
        session['user'] = {'type': self.user.user_type, 'user_id': self.user.user_id}
        session.save()

        url = f'/helios/elections/{self.election.uuid}/compute_tally'
        self.client.get(url)
        csrf_token = self.client.session.get('csrf_token', '')

        response = self.client.post(url, {'csrf_token': csrf_token})

        # Should show pending votes message, not redirect
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'still being processed')

        # Election should not have started tallying
        self.election.refresh_from_db()
        self.assertIsNone(self.election.tallying_started_at)


class UserSearchTests(WebTest):
    """Test user search functionality for site administrators"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        """Set up test data"""
        self.site_admin = auth_models.User.objects.get(user_id='mccio@github.com', user_type='google')
        self.regular_user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.fb_user = auth_models.User.objects.filter(user_type='facebook').first()

        # Create test elections
        self.election1, _ = models.Election.get_or_create(
            short_name='test-user-search-1',
            name='Test User Search Election 1',
            description='Test Election 1',
            admin=self.regular_user
        )
        if not self.election1.uuid:
            self.election1.uuid = str(uuid.uuid4())
            self.election1.save()

        self.election2, _ = models.Election.get_or_create(
            short_name='test-user-search-2',
            name='Test User Search Election 2',
            description='Test Election 2',
            admin=self.fb_user
        )
        if not self.election2.uuid:
            self.election2.uuid = str(uuid.uuid4())
            self.election2.save()

        # Add regular_user as additional admin to election2
        self.election2.admins.add(self.regular_user)

        # Add regular_user as voter to election2
        self.voter = models.Voter.objects.create(
            uuid=str(uuid.uuid4()),
            election=self.election2,
            user=self.regular_user,
            voter_email=self.regular_user.user_id,
            voter_name=self.regular_user.name
        )

        # Add regular_user as trustee to election1
        self.trustee = models.Trustee.objects.create(
            election=self.election1,
            uuid=str(uuid.uuid4()),
            name=self.regular_user.name,
            email=self.regular_user.user_id,
            secret='test-secret',
            public_key_hash='test-hash'
        )

    def setup_login(self, user):
        """Set up session for a user"""
        self.client.get("/")  # Initialize session
        session = self.client.session
        session['user'] = {'type': user.user_type, 'user_id': user.user_id}
        session.save()

    def test_user_search_requires_admin(self):
        """Test that user search page requires site admin privileges"""
        # Not logged in - should return 403
        response = self.client.get('/helios/stats/user-search')
        self.assertStatusCode(response, 403)

        # Regular user - should return 403
        self.setup_login(self.regular_user)
        response = self.client.get('/helios/stats/user-search')
        self.assertStatusCode(response, 403)

    def test_user_search_accessible_to_site_admin(self):
        """Test that user search page is accessible to site admin"""
        self.setup_login(self.site_admin)
        response = self.client.get('/helios/stats/user-search')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'User Search')

    def test_user_search_empty_query(self):
        """Test user search with no query returns prompt"""
        self.setup_login(self.site_admin)
        response = self.client.get('/helios/stats/user-search')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Enter a search term')

    def test_user_search_by_name(self):
        """Test searching for users by name"""
        self.setup_login(self.site_admin)
        response = self.client.get('/helios/stats/user-search?q=Ben')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Ben Adida')
        self.assertContains(response, 'ben@adida.net')

    def test_user_search_by_user_id(self):
        """Test searching for users by user ID"""
        self.setup_login(self.site_admin)
        response = self.client.get('/helios/stats/user-search?q=ben@adida.net')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Ben Adida')
        self.assertContains(response, 'ben@adida.net')

    def test_user_search_shows_elections_as_admin(self):
        """Test that search results show elections where user is admin"""
        self.setup_login(self.site_admin)
        response = self.client.get('/helios/stats/user-search?q=ben@adida.net')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Elections as Administrator')
        self.assertContains(response, 'Test User Search Election 1')
        self.assertContains(response, 'Test User Search Election 2')

    def test_user_search_shows_elections_as_voter(self):
        """Test that search results show elections where user is voter"""
        self.setup_login(self.site_admin)
        response = self.client.get('/helios/stats/user-search?q=ben@adida.net')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Elections as Voter')
        self.assertContains(response, 'Test User Search Election 2')

    def test_user_search_shows_elections_as_trustee(self):
        """Test that search results show elections where user is trustee"""
        self.setup_login(self.site_admin)
        response = self.client.get('/helios/stats/user-search?q=ben@adida.net')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Elections as Trustee')
        self.assertContains(response, 'Test User Search Election 1')

    def test_user_search_no_results(self):
        """Test user search with query that returns no results"""
        self.setup_login(self.site_admin)
        response = self.client.get('/helios/stats/user-search?q=nonexistent@example.com')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'No users found')

    def test_user_search_case_insensitive(self):
        """Test that user search is case insensitive"""
        self.setup_login(self.site_admin)
        response = self.client.get('/helios/stats/user-search?q=BEN')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Ben Adida')

    def test_user_search_shows_user_type(self):
        """Test that search results show user type"""
        self.setup_login(self.site_admin)
        response = self.client.get('/helios/stats/user-search?q=ben@adida.net')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'User Type')
        self.assertContains(response, 'google')

    def test_user_search_shows_admin_status(self):
        """Test that search results show site admin status"""
        self.setup_login(self.site_admin)

        # Search for site admin
        response = self.client.get('/helios/stats/user-search?q=mccio')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Site Admin')
        self.assertContains(response, 'Yes')

        # Search for regular user
        response = self.client.get('/helios/stats/user-search?q=ben@adida.net')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'Site Admin')
        self.assertContains(response, 'No')


class VoterUploadRestrictionTests(WebTest):
    """Tests for voter upload restrictions when election is tallied (issue #455)"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-upload-restriction',
            name='Test Upload Restriction',
            description='Test',
            admin=self.user
        )
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()

    def setup_login(self):
        self.client.get("/")
        session = self.client.session
        session['user'] = {'type': self.user.user_type, 'user_id': self.user.user_id}
        session.save()

    def test_can_modify_voters_allowed_by_default(self):
        can_modify, reason = self.election.can_modify_voters()
        self.assertTrue(can_modify)
        self.assertIsNone(reason)

    def test_can_modify_voters_blocked_when_encrypted_tally_exists(self):
        # Set in memory only - the method just checks truthiness
        self.election.encrypted_tally = True

        can_modify, reason = self.election.can_modify_voters()
        self.assertFalse(can_modify)
        self.assertEqual(reason, "Election has been tallied")

    def test_can_modify_voters_blocked_when_tallying_started(self):
        self.election.tallying_started_at = datetime.datetime.utcnow()
        self.election.save()

        can_modify, reason = self.election.can_modify_voters()
        self.assertFalse(can_modify)
        self.assertEqual(reason, "Tallying has started")

    def test_voter_upload_view_returns_403_when_blocked(self):
        self.setup_login()
        self.election.tallying_started_at = datetime.datetime.utcnow()
        self.election.save()

        response = self.client.get("/helios/elections/%s/voters/upload" % self.election.uuid)
        self.assertStatusCode(response, 403)

    def test_voters_list_shows_disabled_button_when_blocked(self):
        self.setup_login()
        self.election.tallying_started_at = datetime.datetime.utcnow()
        self.election.save()

        response = self.client.get("/helios/elections/%s/voters/list" % self.election.uuid)
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'disabled')
        self.assertContains(response, 'Tallying has started')


class VoterDeleteRestrictionTests(WebTest):
    """Tests for voter deletion restrictions when tallying has begun (issue #470)"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.user = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-delete-restriction',
            name='Test Delete Restriction',
            description='Test',
            admin=self.user
        )
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()
        # Create a voter to test deletion
        self.voter = models.Voter.objects.create(
            uuid=str(uuid.uuid4()),
            election=self.election,
            voter_email='voter@test.com',
            voter_name='Test Voter'
        )

    def setup_login(self):
        self.client.get("/")
        session = self.client.session
        session['user'] = {'type': self.user.user_type, 'user_id': self.user.user_id}
        session.save()

    def test_voter_delete_allowed_by_default(self):
        """Voter deletion should be allowed before tallying starts"""
        self.setup_login()
        response = self.client.post("/helios/elections/%s/voters/%s/delete" % (
            self.election.uuid, self.voter.uuid),
            {"csrf_token": self.client.session["csrf_token"]})
        # Should redirect (302) on successful deletion
        self.assertStatusCode(response, 302)

    def test_voter_delete_blocked_when_tallying_started(self):
        """Voter deletion should be blocked once tallying has started"""
        self.setup_login()
        self.election.tallying_started_at = datetime.datetime.utcnow()
        self.election.save()

        response = self.client.post("/helios/elections/%s/voters/%s/delete" % (
            self.election.uuid, self.voter.uuid),
            {"csrf_token": self.client.session["csrf_token"]})
        self.assertStatusCode(response, 403)

    def test_voters_list_shows_delete_button_when_allowed(self):
        """Voter list should show delete [x] button when deletion is allowed"""
        self.setup_login()

        response = self.client.get("/helios/elections/%s/voters/list" % self.election.uuid)
        self.assertStatusCode(response, 200)
        # Check for the delete [x] button (a POST form, so that it carries a CSRF token)
        self.assertContains(response, '>x</button></form>]')

    def test_voters_list_hides_delete_button_when_blocked(self):
        """Voter list should hide delete [x] button when tallying has started"""
        self.setup_login()
        self.election.tallying_started_at = datetime.datetime.utcnow()
        self.election.save()

        response = self.client.get("/helios/elections/%s/voters/list" % self.election.uuid)
        self.assertStatusCode(response, 200)
        # Check that the delete button is not present
        self.assertNotContains(response, '>x</button></form>]')



class MergeDuplicateUsersTests(TestCase):
    """Issue #506: merging GitHub users whose user_id differs only in case."""

    def setUp(self):
        from django.db import connection
        # duplicates can't be created while the constraint exists; drop it for this test's transaction
        constraint = [c for c in auth_models.User._meta.constraints if c.name == 'helios_auth_user_ci_unique_github'][0]
        with connection.schema_editor() as editor:
            editor.remove_constraint(auth_models.User, constraint)

        self.logged_in = auth_models.User.objects.create(user_type='github', user_id='Alice', name='Alice', info={'email': 'a@example.com'}, token={})
        self.uploaded = auth_models.User.objects.create(user_type='github', user_id='alice', name='alice', info={}, token=None)
        self.e1 = models.Election.get_or_create(short_name='e1', name='E1', description='', admin=self.uploaded)[0]
        self.e2 = models.Election.get_or_create(short_name='e2', name='E2', description='', admin=self.logged_in)[0]
        self.e2.admins.add(self.uploaded)
        self.v1 = models.Voter.register_user_in_election(self.logged_in, self.e1)
        self.v2 = models.Voter.register_user_in_election(self.uploaded, self.e2)

    def run_command(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('merge_duplicate_users', *args, stdout=out)
        return out.getvalue()

    def test_merge(self):
        out = self.run_command()
        self.assertIn("1 group(s) merged, 0 skipped", out)

        self.assertEqual(list(auth_models.User.objects.filter(user_type='github').values_list('id', flat=True)), [self.logged_in.id])
        self.assertEqual(auth_models.User.get_by_type_and_id('github', 'alice').id, self.logged_in.id)

        self.v2.refresh_from_db()
        self.assertEqual(self.v2.user_id, self.logged_in.id)
        # published voter hashes depend on voter_login_id, so it must not change
        self.assertEqual(self.v2.voter_login_id, 'alice')
        self.assertEqual(models.Election.objects.get(id=self.e1.id).admin_id, self.logged_in.id)
        self.assertEqual(list(self.e2.admins.all()), [self.logged_in])

    def test_merge_keeps_hash_of_voter_without_login_id(self):
        # voters registered before #440 have no voter_login_id; their hash comes from user.user_id
        models.Voter.objects.filter(id=self.v2.id).update(voter_login_id=None)
        self.v2.refresh_from_db()
        hash_before = self.v2.voter_id_hash

        self.run_command()

        self.v2.refresh_from_db()
        self.assertEqual(self.v2.user_id, self.logged_in.id)
        self.assertEqual(self.v2.voter_id_hash, hash_before)

    def test_skips_when_login_id_would_clash(self):
        models.Voter.objects.filter(id=self.v2.id).update(voter_login_id=None)
        models.Voter.objects.create(uuid=str(uuid.uuid4()), election=self.e2, voter_login_id='alice', voter_email='x@example.com', voter_name='x')
        out = self.run_command()
        self.assertIn("SKIPPED", out)
        self.assertEqual(auth_models.User.objects.filter(user_type='github').count(), 2)

    def test_skips_when_moved_voter_has_voted(self):
        models.Voter.objects.filter(id=self.v2.id).update(cast_at=datetime.datetime.utcnow())
        out = self.run_command()
        self.assertIn("cast a ballot", out)
        self.assertEqual(auth_models.User.objects.filter(user_type='github').count(), 2)
        self.v2.refresh_from_db()
        self.assertEqual(self.v2.user_id, self.uploaded.id)

    def test_merges_when_only_kept_user_has_voted(self):
        models.Voter.objects.filter(id=self.v1.id).update(cast_at=datetime.datetime.utcnow())
        out = self.run_command()
        self.assertIn("1 group(s) merged", out)
        self.v1.refresh_from_db()
        self.assertEqual(self.v1.user_id, self.logged_in.id)

    def test_park_voter_twice_in_same_election(self):
        v3 = models.Voter.register_user_in_election(self.uploaded, self.e1)
        models.Voter.objects.filter(id=v3.id).update(voter_login_id=None)
        v3.refresh_from_db()
        hashes_before = {v.id: v.voter_id_hash for v in models.Voter.objects.all()}

        out = self.run_command('--park')
        self.assertIn("PARKED", out)
        self.assertIn("0 skipped, 1 parked", out)

        self.uploaded.refresh_from_db()
        self.assertEqual(self.uploaded.user_id, 'alice.dup%d' % self.uploaded.id)
        # login now finds exactly one user
        self.assertEqual(auth_models.User.get_by_type_and_id('github', 'alice').id, self.logged_in.id)
        # voters stay on the parked user, with unchanged hashes
        v3.refresh_from_db()
        self.assertEqual(v3.user_id, self.uploaded.id)
        self.assertEqual({v.id: v.voter_id_hash for v in models.Voter.objects.all()}, hashes_before)
        # admin links move to the kept user
        self.assertEqual(models.Election.objects.get(id=self.e1.id).admin_id, self.logged_in.id)
        self.assertEqual(list(self.e2.admins.all()), [self.logged_in])

    def test_park_voted_voter_untouched(self):
        cast_at = datetime.datetime(2026, 1, 1)
        models.Voter.objects.filter(id=self.v2.id).update(cast_at=cast_at)
        models.Election.objects.filter(id=self.e2.id).update(voting_ended_at=datetime.datetime(2026, 1, 2))
        out = self.run_command('--park')
        self.assertIn("PARKED", out)
        self.v2.refresh_from_db()
        self.assertEqual(self.v2.user_id, self.uploaded.id)
        self.assertEqual(self.v2.cast_at, cast_at)
        self.assertEqual(self.v2.voter_login_id, 'alice')

    def test_park_skips_voted_in_open_election(self):
        # once the kept user can log in, the person could vote again in e2
        models.Voter.objects.filter(id=self.v2.id).update(cast_at=datetime.datetime(2026, 1, 1))
        out = self.run_command('--park')
        self.assertIn("voting is still open", out)
        self.uploaded.refresh_from_db()
        self.assertEqual(self.uploaded.user_id, 'alice')

    def test_park_fills_login_id_on_voted_voter_after_voting_ended(self):
        cast_at = datetime.datetime(2026, 1, 1)
        models.Voter.objects.filter(id=self.v2.id).update(cast_at=cast_at, voter_login_id=None)
        models.Election.objects.filter(id=self.e2.id).update(voting_ended_at=datetime.datetime(2026, 1, 2))
        self.v2.refresh_from_db()
        hash_before = self.v2.voter_id_hash

        out = self.run_command('--park', '--dry-run')
        self.assertIn("will set voter_login_id = 'alice' on voter %s" % self.v2.uuid, out)
        self.v2.refresh_from_db()
        self.assertIsNone(self.v2.voter_login_id)

        out = self.run_command('--park')
        self.assertIn("PARKED", out)
        self.uploaded.refresh_from_db()
        self.assertEqual(self.uploaded.user_id, 'alice.dup%d' % self.uploaded.id)
        self.v2.refresh_from_db()
        self.assertEqual(self.v2.user_id, self.uploaded.id)
        self.assertEqual(self.v2.cast_at, cast_at)
        self.assertEqual(self.v2.voter_login_id, 'alice')
        self.assertEqual(self.v2.voter_id_hash, hash_before)

    def test_park_warns_when_person_voted_twice_in_one_election(self):
        v3 = models.Voter.register_user_in_election(self.uploaded, self.e1)
        now = datetime.datetime(2026, 1, 1)
        models.Voter.objects.filter(id__in=[self.v1.id, v3.id]).update(cast_at=now)
        models.Election.objects.filter(id=self.e1.id).update(voting_ended_at=datetime.datetime(2026, 1, 2))
        out = self.run_command('--park', '--dry-run')
        self.assertIn("WOULD PARK", out)
        self.assertIn("WARNING: this person has more than one voter that has voted in election e1", out)

    def test_park_skips_voted_voter_needing_login_id_while_voting_open(self):
        models.Voter.objects.filter(id=self.v2.id).update(cast_at=datetime.datetime(2026, 1, 1), voter_login_id=None)
        out = self.run_command('--park')
        self.assertIn("voting is still open", out)
        self.v2.refresh_from_db()
        self.assertIsNone(self.v2.voter_login_id)

    def test_park_skips_two_voters_needing_same_login_id(self):
        models.Voter.objects.filter(id=self.v2.id).update(voter_login_id=None)
        models.Voter.objects.create(uuid=str(uuid.uuid4()), election=self.e2, user=self.uploaded, voter_login_id=None)
        out = self.run_command('--park')
        self.assertIn("login id already taken", out)
        self.uploaded.refresh_from_db()
        self.assertEqual(self.uploaded.user_id, 'alice')

    def test_park_dry_run_changes_nothing(self):
        models.Voter.register_user_in_election(self.uploaded, self.e1)
        out = self.run_command('--park', '--dry-run')
        self.assertIn("WOULD PARK", out)
        self.uploaded.refresh_from_db()
        self.assertEqual(self.uploaded.user_id, 'alice')

    def test_park_still_skips_login_id_clash(self):
        models.Voter.objects.filter(id=self.v2.id).update(voter_login_id=None)
        models.Voter.objects.create(uuid=str(uuid.uuid4()), election=self.e2, voter_login_id='alice', voter_email='x@example.com', voter_name='x')
        out = self.run_command('--park')
        self.assertIn("SKIPPED", out)
        self.uploaded.refresh_from_db()
        self.assertEqual(self.uploaded.user_id, 'alice')

    def test_merge_keeps_soft_deleted_elections(self):
        self.e1.soft_delete()
        self.run_command()
        self.assertEqual(models.Election.objects_with_deleted.get(id=self.e1.id).admin_id, self.logged_in.id)

    def test_dry_run_changes_nothing(self):
        out = self.run_command('--dry-run')
        self.assertIn("WOULD MERGE", out)
        self.assertEqual(auth_models.User.objects.filter(user_type='github').count(), 2)

    def test_skips_when_both_users_vote_in_same_election(self):
        models.Voter.register_user_in_election(self.uploaded, self.e1)
        out = self.run_command()
        self.assertIn("SKIPPED", out)
        self.assertIn("e1", out)
        self.assertEqual(auth_models.User.objects.filter(user_type='github').count(), 2)


class UserCaseInsensitiveConstraintTests(TestCase):

    def test_github_case_duplicate_rejected(self):
        from django.db import IntegrityError, transaction
        auth_models.User.objects.create(user_type='github', user_id='Alice', info={})
        with transaction.atomic(), self.assertRaises(IntegrityError):
            auth_models.User.objects.create(user_type='github', user_id='alice', info={})

    def test_other_types_stay_case_sensitive(self):
        auth_models.User.objects.create(user_type='cas', user_id='Alice', info={})
        auth_models.User.objects.create(user_type='cas', user_id='alice', info={})
        self.assertEqual(auth_models.User.objects.filter(user_type='cas').count(), 2)

    def test_user_delete(self):
        u = auth_models.User.objects.create(user_type='github', user_id='Alice', info={})
        u.delete()
        self.assertFalse(auth_models.User.objects.filter(user_type='github').exists())


class TieResultViewTests(WebTest):
    fixtures = ['users.json', 'election.json']
    allow_database_queries = True

    def setUp(self):
        self.election = models.Election.objects.get(short_name='test')
        question = self.election.questions[0]
        question['max'] = 2
        question['result_type'] = 'relative'
        self.election.questions = [question]
        self.election.result_released_at = datetime.datetime.utcnow()

    def view(self):
        self.election.save()
        return self.client.get(f'/helios/elections/{self.election.uuid}/view')

    def test_tie_shown_on_results(self):
        self.election.result = [[6, 3, 3]]
        response = self.view()
        self.assertEqual(response.content.decode().count('<em>(tied)</em>'), 2)
        self.assertContains(response, 'so 1 seat is left unfilled')

    def test_no_tie_on_results(self):
        self.election.result = [[6, 4, 3]]
        response = self.view()
        self.assertNotContains(response, '(tied)')
        self.assertNotContains(response, 'left unfilled')


class TrusteeUploadDecryptionTests(WebTest):
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-upload-decryption', name='Test Upload Decryption',
            description='Upload decryption', admin=admin)
        self.election.uuid = str(uuid.uuid4())
        self.election.questions = [{"answer_urls": [None, None], "answers": ["Yes", "No"], "choice_type": "approval", "max": 1, "min": 0, "question": "Test?", "result_type": "absolute", "short_name": "Test?", "tally_type": "homomorphic"}]
        self.election.save()
        self.election.generate_trustee(views.ELGAMAL_PARAMS)
        voter = models.Voter(uuid=str(uuid.uuid4()), election=self.election, voter_login_id='v1',
                             voter_name='Voter One', voter_email='v1@example.com')
        voter.generate_password()
        voter.save()
        self.election.freeze()

        tally = self.election.init_tally()
        tally.add_vote(homomorphic.EncryptedVote.fromElectionAndAnswers(self.election, [[0]]), verify_p=False)
        self.election.encrypted_tally = tally
        self.election.save()

        self.trustee = self.election.get_helios_trustee()
        self.url = "/helios/elections/%s/trustees/%s/upload-decryption" % (self.election.uuid, self.trustee.uuid)

    def factors_and_proofs(self):
        tally = self.election.encrypted_tally
        tally.init_election(self.election)
        return tally.decryption_factors_and_proofs(self.trustee.secret_key)

    def payload(self, factors, proofs):
        return utils.to_json({
            'decryption_factors': [[str(f) for f in q] for q in factors],
            'decryption_proofs': [[datatypes.LDObject.instantiate(p, datatype='legacy/EGZKProof').toDict() for p in q] for q in proofs]})

    def login_trustee(self):
        session = self.client.session
        session['helios_trustee_uuid'] = self.trustee.uuid
        session.save()
        self.client.get("/helios/elections/%s/trustees/%s/decrypt-and-prove" % (self.election.uuid, self.trustee.uuid))
        return self.client.session['csrf_token']

    def stored_factors(self):
        return models.Trustee.objects.get(id=self.trustee.id).decryption_factors

    def test_upload_requires_trustee_login(self):
        factors, proofs = self.factors_and_proofs()
        response = self.client.post(self.url, {'factors_and_proofs': self.payload(factors, proofs)})
        self.assertStatusCode(response, 403)
        self.assertIsNone(self.stored_factors())

    def test_upload_requires_csrf_token(self):
        self.login_trustee()
        factors, proofs = self.factors_and_proofs()
        response = self.client.post(self.url, {'factors_and_proofs': self.payload(factors, proofs)})
        self.assertStatusCode(response, 400)
        self.assertIsNone(self.stored_factors())

    def test_trustee_upload(self):
        csrf_token = self.login_trustee()
        factors, proofs = self.factors_and_proofs()
        response = self.client.post(self.url, {'factors_and_proofs': self.payload(factors, proofs), 'csrf_token': csrf_token})
        self.assertEqual(response.content, b"SUCCESS")
        self.assertEqual(self.stored_factors(), factors)

    def test_factor_outside_subgroup_rejected(self):
        csrf_token = self.login_trustee()
        p = self.election.public_key.p

        for _ in range(50):
            factors, proofs = self.factors_and_proofs()
            even = [a for a, proof in enumerate(proofs[0]) if proof.challenge % 2 == 0]
            if even:
                break
        self.assertTrue(even)
        factors[0][even[0]] = p - factors[0][even[0]]

        response = self.client.post(self.url, {'factors_and_proofs': self.payload(factors, proofs), 'csrf_token': csrf_token})
        self.assertEqual(response.content, b"FAILURE")
        self.assertIsNone(self.stored_factors())

    def test_malformed_uploads_rejected(self):
        csrf_token = self.login_trustee()
        factors, proofs = self.factors_and_proofs()
        good = utils.from_json(self.payload(factors, proofs))
        bad_payloads = [
            utils.to_json({'decryption_factors': None, 'decryption_proofs': good['decryption_proofs']}),
            utils.to_json({'decryption_factors': good['decryption_factors'], 'decryption_proofs': None}),
            utils.to_json({'decryption_proofs': good['decryption_proofs']}),
            utils.to_json({'decryption_factors': [[]], 'decryption_proofs': [[]]}),
            utils.to_json({'decryption_factors': [["not-a-number"]], 'decryption_proofs': good['decryption_proofs']}),
            utils.to_json(None),
            '',
            'not json',
        ]
        for payload in bad_payloads:
            response = self.client.post(self.url, {'factors_and_proofs': payload, 'csrf_token': csrf_token})
            self.assertEqual(response.content, b"FAILURE", payload)
        response = self.client.post(self.url, {'csrf_token': csrf_token})
        self.assertEqual(response.content, b"FAILURE")
        self.assertIsNone(self.stored_factors())


class TrusteeCheckTests(WebTest):
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-trustee-check', name='Test Trustee Check',
            description='Trustee check', admin=admin)
        self.election.uuid = str(uuid.uuid4())
        self.election.save()
        self.election.generate_trustee(views.ELGAMAL_PARAMS)
        self.trustee = self.election.get_helios_trustee()

    def test_unknown_trustee_is_404(self):
        response = self.client.get("/helios/elections/%s/trustees/%s/check-sk" % (self.election.uuid, uuid.uuid4()))
        self.assertStatusCode(response, 404)

    def test_known_trustee_not_logged_in_is_403(self):
        response = self.client.get("/helios/elections/%s/trustees/%s/check-sk" % (self.election.uuid, self.trustee.uuid))
        self.assertStatusCode(response, 403)


class VoterPasswordLoginReturnUrlTests(WebTest):
    """After a voter logs in with a password, they stay on this site."""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-voter-login-return', name='Test Voter Login Return',
            description='Test Election', admin=admin)
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()
        self.election.questions = [{"answer_urls": [None, None], "answers": ["Yes", "No"], "choice_type": "approval", "max": 1, "min": 0, "question": "Test?", "result_type": "absolute", "short_name": "Test?", "tally_type": "homomorphic"}]
        self.election.generate_trustee(views.ELGAMAL_PARAMS)

        self.voter = models.Voter.objects.create(
            uuid=str(uuid.uuid4()), election=self.election, voter_email='voter@example.com',
            voter_name='Test Voter', voter_login_id='testvoter')
        self.voter.generate_password()
        self.voter.save()
        self.election.freeze()

        self.login_url = f'/helios/elections/{self.election.uuid}/password_voter_login'
        self.cast_confirm_url = f'/helios/elections/{self.election.uuid}/cast_confirm'

    def _login(self, password, return_url, query=''):
        self.client.get("/")
        return self.client.post(self.login_url + query, {
            'csrf_token': self.client.session['csrf_token'], 'voter_id': 'testvoter',
            'password': password, 'return_url': return_url})

    def test_login_keeps_return_url_on_site(self):
        for return_url in ['@example.com/elsewhere', '.example.com/elsewhere', 'https://example.com/elsewhere']:
            response = self._login(self.voter.voter_password, return_url)
            self.assertEqual(response['Location'], settings.SECURE_URL_HOST + self.cast_confirm_url)

    def test_login_follows_return_url_on_site(self):
        return_url = f'/helios/elections/{self.election.uuid}/view'
        response = self._login(self.voter.voter_password, return_url)
        self.assertEqual(response['Location'], settings.SECURE_URL_HOST + return_url)

    def test_bad_login_keeps_login_url_on_site(self):
        response = self._login('wrong', '/', '?' + urlencode({'login_url': '@example.com/elsewhere'}))
        self.assertTrue(response['Location'].startswith(settings.SECURE_URL_HOST + self.cast_confirm_url + '?'),
                        response['Location'])


    def test_head_request_is_answered_like_get(self):
        # link checkers send HEAD for the emailed login link; it must not fail the POST-only CSRF check
        url = self.login_url + '?' + urlencode({'return_url': '/'})
        get_response = self.client.get(url)
        head_response = self.client.head(url)
        self.assertEqual(head_response.status_code, get_response.status_code)
        self.assertEqual(head_response.get('Location'), get_response.get('Location'))
        self.assertEqual(head_response.content, b'')


class UndecryptableTallyTests(WebTest):
    """Decryption factors that don't decrypt the tally leave no result, and don't break the election page."""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-undecryptable-tally', name='Test Undecryptable Tally',
            description='Undecryptable tally', admin=self.admin)
        self.election.uuid = str(uuid.uuid4())
        self.election.questions = [{"answer_urls": [None, None], "answers": ["Yes", "No"], "choice_type": "approval", "max": 1, "min": 0, "question": "Test?", "result_type": "absolute", "short_name": "Test?", "tally_type": "homomorphic"}]
        self.election.save()
        self.election.generate_trustee(views.ELGAMAL_PARAMS)
        voter = models.Voter(uuid=str(uuid.uuid4()), election=self.election, voter_login_id='v1',
                             voter_name='Voter One', voter_email='v1@example.com')
        voter.generate_password()
        voter.save()
        self.election.freeze()

        tally = self.election.init_tally()
        tally.add_vote(homomorphic.EncryptedVote.fromElectionAndAnswers(self.election, [[0]]), verify_p=False)
        self.election.encrypted_tally = tally
        self.election.save()

        self.trustee = self.election.get_helios_trustee()

    def set_trustee_factors(self, factors):
        self.trustee.decryption_factors = factors
        self.trustee.save()

    def correct_factors(self):
        tally = self.election.encrypted_tally
        tally.init_election(self.election)
        factors, _ = tally.decryption_factors_and_proofs(self.trustee.secret_key)
        return factors

    def login_admin(self):
        self.client.get("/")
        session = self.client.session
        session['user'] = {'type': self.admin.user_type, 'user_id': self.admin.user_id}
        session.save()

    def combine(self):
        self.login_admin()
        return self.client.post("/helios/elections/%s/combine_decryptions" % self.election.uuid,
                                {'csrf_token': self.client.session['csrf_token']})

    def test_bad_factors_are_not_saved_as_result(self):
        # factors of 1 leave the ciphertext's beta as-is, which isn't a small power of g
        self.set_trustee_factors([[1 for _ in q] for q in self.correct_factors()])
        with self.assertLogs(level='ERROR'):
            response = self.combine()
        self.assertContains(response, "don't decrypt the tally, so no result was saved")
        self.assertIsNone(models.Election.objects.get(uuid=self.election.uuid).result)

    def test_good_factors_are_saved_as_result(self):
        self.set_trustee_factors(self.correct_factors())
        response = self.combine()
        self.assertRedirects(response, "/helios/elections/%s/view" % self.election.uuid)
        self.assertEqual(models.Election.objects.get(uuid=self.election.uuid).result, [[1, 0]])

    def test_view_with_undecrypted_counts_does_not_500(self):
        # a result saved before this check existed can hold None counts
        self.election.result = [[None, None]]
        self.election.result_released_at = datetime.datetime.utcnow()
        self.election.save()
        response = self.client.get("/helios/elections/%s/view" % self.election.uuid)
        self.assertContains(response, "The tally could not be decrypted")

    def test_undecrypted_result_cannot_be_released(self):
        self.election.result = [[None, None]]
        self.election.save()
        self.set_trustee_factors(self.correct_factors())
        self.login_admin()
        response = self.client.get("/helios/elections/%s/view" % self.election.uuid)
        # the admin is offered to combine the decryptions again, not to release
        self.assertNotContains(response, 'release result')
        self.assertContains(response, 'compute results')
        self.election.release_result()
        self.assertIsNone(self.election.result_released_at)

    def test_undecrypted_result_is_replaced_by_good_combination(self):
        self.election.result = [[None, None]]
        self.election.save()
        self.set_trustee_factors(self.correct_factors())
        response = self.combine()
        self.assertRedirects(response, "/helios/elections/%s/view" % self.election.uuid)
        self.assertEqual(models.Election.objects.get(uuid=self.election.uuid).result, [[1, 0]])


class TrusteeUploadPkTests(WebTest):
    """A trustee can replace their key until the election is frozen, but not after."""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-upload-pk', name='Test Upload PK',
            description='Upload pk', admin=admin)
        self.election.uuid = str(uuid.uuid4())
        self.election.questions = [{"answer_urls": [None, None], "answers": ["Yes", "No"], "choice_type": "approval", "max": 1, "min": 0, "question": "Test?", "result_type": "absolute", "short_name": "Test?", "tally_type": "homomorphic"}]
        self.election.save()
        self.election.generate_trustee(views.ELGAMAL_PARAMS)
        voter = models.Voter(uuid=str(uuid.uuid4()), election=self.election, voter_login_id='v1',
                             voter_name='Voter One', voter_email='v1@example.com')
        voter.generate_password()
        voter.save()
        self.trustee = self.election.get_helios_trustee()
        self.original_pk_hash = self.trustee.public_key_hash
        self.base = "/helios/elections/%s/trustees/%s" % (self.election.uuid, self.trustee.uuid)

    def login_trustee(self):
        self.client.get("/")
        session = self.client.session
        session['helios_trustee_uuid'] = self.trustee.uuid
        session.save()
        return self.client.session['csrf_token']

    def upload_new_key(self):
        csrf_token = self.login_trustee()
        keypair = views.ELGAMAL_PARAMS.generate_keypair()
        pok = keypair.sk.prove_sk(algs.DLog_challenge_generator)
        public_key_json = utils.to_json({
            'public_key': datatypes.LDObject.instantiate(keypair.pk, datatype='legacy/EGPublicKey').toDict(),
            'pok': datatypes.LDObject.instantiate(pok, datatype='legacy/DLogProof').toDict()})
        return self.client.post(self.base + "/upoad-pk", {'csrf_token': csrf_token, 'public_key_json': public_key_json})

    def stored_pk_hash(self):
        return models.Trustee.objects.get(id=self.trustee.id).public_key_hash

    def test_key_can_be_replaced_before_freeze(self):
        response = self.upload_new_key()
        self.assertStatusCode(response, 302)
        self.assertNotEqual(self.stored_pk_hash(), self.original_pk_hash)

    def test_key_cannot_be_replaced_after_freeze(self):
        self.election.freeze()
        response = self.upload_new_key()
        self.assertStatusCode(response, 403)
        self.assertEqual(self.stored_pk_hash(), self.original_pk_hash)

    def test_freeze_during_upload_keeps_original_key(self):
        # the election freezes after the upload's first check but before it saves
        real_verify = algs.EGPublicKey.verify_sk_proof
        def verify_then_freeze(pk, *args, **kwargs):
            models.Election.objects.get(pk=self.election.pk).freeze()
            return real_verify(pk, *args, **kwargs)
        with mock.patch.object(algs.EGPublicKey, 'verify_sk_proof', verify_then_freeze):
            response = self.upload_new_key()
        self.assertStatusCode(response, 403)
        self.assertEqual(self.stored_pk_hash(), self.original_pk_hash)

    def test_key_generator_unavailable_after_freeze(self):
        self.login_trustee()
        self.assertStatusCode(self.client.get(self.base + "/keygenerator"), 200)
        self.election.freeze()
        self.assertStatusCode(self.client.get(self.base + "/keygenerator"), 403)


class CookieTestMissingContinueUrlTests(WebTest):
    """The cookie-test pages send a request without continue_url home instead of 500ing."""

    def test_missing_continue_url_redirects_home(self):
        for path in ['/helios/testcookie', '/helios/testcookie_2', '/helios/nocookies']:
            response = self.client.get(path)
            self.assertStatusCode(response, 302)
            self.assertEqual(response['Location'], settings.SECURE_URL_HOST + "/", path)

    def test_continue_url_still_followed(self):
        continue_url = settings.SECURE_URL_HOST + "/booth/vote.html"
        response = self.client.get('/helios/testcookie', {'continue_url': continue_url})
        self.assertStatusCode(response, 302)
        self.assertIn(urlencode({'continue_url': continue_url}), response['Location'])


class RequeueStuckTasksTests(TestCase):
    def _task_result(self, task_path, started_minutes_ago):
        return DBTaskResult.objects.create(
            status=TaskResultStatus.RUNNING, task_path=task_path, args_kwargs={'args': [1], 'kwargs': {}},
            backend_name='default', run_after=timezone.now(),
            started_at=timezone.now() - datetime.timedelta(minutes=started_minutes_ago))

    def test_requeues_only_old_running_tasks(self):
        stuck = self._task_result('helios.tasks.election_compute_tally', 180)
        running = self._task_result('helios.tasks.election_compute_tally', 10)
        bulk_email = self._task_result('helios.tasks.voters_email', 180)

        out = StringIO()
        call_command('requeue_stuck_tasks', '--older-than', '120', stdout=out)

        for task_result in (stuck, running, bulk_email):
            task_result.refresh_from_db()
        self.assertEqual(stuck.status, TaskResultStatus.READY)
        self.assertIsNone(stuck.started_at)
        self.assertEqual(running.status, TaskResultStatus.RUNNING)
        self.assertEqual(bulk_email.status, TaskResultStatus.RUNNING)
        self.assertIn('requeued 1 tasks', out.getvalue())
        self.assertIn('not requeued: %s' % bulk_email.id, out.getvalue())

    def test_dry_run_changes_nothing(self):
        stuck = self._task_result('helios.tasks.election_compute_tally', 180)
        out = StringIO()
        call_command('requeue_stuck_tasks', '--dry-run', stdout=out)
        stuck.refresh_from_db()
        self.assertEqual(stuck.status, TaskResultStatus.RUNNING)
        self.assertIn('would requeue 1 tasks', out.getvalue())


class NewTrusteeViewTests(WebTest):
    """Adding a trustee from the admin's trustee page"""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.user = auth_models.User.objects.filter(user_type='google').first()
        self.election, _ = models.Election.get_or_create(
            short_name='test-new-trustee',
            name='Test New Trustee Election',
            description='Test Election for adding trustees',
            admin=self.user
        )
        if not self.election.uuid:
            self.election.uuid = str(uuid.uuid4())
            self.election.save()
        self.client.get("/")
        session = self.client.session
        session['user'] = {'type': self.user.user_type, 'user_id': self.user.user_id}
        session.save()
        self.url = f'/helios/elections/{self.election.uuid}/trustees/new'

    def _post(self, name, email):
        return self.client.post(self.url, {
            'csrf_token': self.client.session['csrf_token'],
            'name': name,
            'email': email,
        })

    def test_new_trustee_is_added(self):
        response = self._post('Trustee One', 'trustee1@example.com')
        self.assertStatusCode(response, 302)
        self.assertEqual(models.Trustee.objects.filter(election=self.election, email='trustee1@example.com').count(), 1)

    def test_duplicate_trustee_email_shows_error_instead_of_500(self):
        self._post('Trustee One', 'trustee1@example.com')
        # submitting the same email again (e.g. a double-click or retry) used to raise IntegrityError
        response = self._post('Trustee One Again', 'trustee1@example.com')
        self.assertStatusCode(response, 200)
        self.assertContains(response, 'There is already a trustee with that email address')
        self.assertContains(response, 'value="Trustee One Again"')
        self.assertEqual(models.Trustee.objects.filter(election=self.election, email='trustee1@example.com').count(), 1)


class LegacyClosedElectionProtectionTests(WebTest):
    """Individual ballot ciphertexts and voter identities are withheld after cutoff on closed legacy elections."""
    fixtures = ['users.json']
    allow_database_queries = True

    def setUp(self):
        self.admin = auth_models.User.objects.get(user_id='ben@adida.net', user_type='google')
        self.election, _ = models.Election.get_or_create(
            short_name='test-legacy-protection',
            name='Test Legacy Protection',
            description='Test withholding ciphertexts and voter identities on closed legacy elections',
            admin=self.admin,
        )
        self.election.uuid = str(uuid.uuid4())
        self.election.questions = [{
            "answer_urls": [None, None],
            "answers": ["Yes", "No"],
            "choice_type": "approval",
            "max": 1,
            "min": 0,
            "question": "Test?",
            "result_type": "absolute",
            "short_name": "Test?",
            "tally_type": "homomorphic",
        }]
        self.election.save()
        self.election.generate_trustee(views.ELGAMAL_PARAMS)

        self.voter_a = models.Voter(
            uuid='bbbbbbbb-0000-0000-0000-000000000001',
            election=self.election,
            voter_login_id='alice_login',
            voter_name='Alice Secretname',
            voter_email='alice@example.com',
        )
        self.voter_a.generate_password()
        self.voter_a.save()

        self.voter_b = models.Voter(
            uuid='aaaaaaaa-0000-0000-0000-000000000002',
            election=self.election,
            voter_login_id='zack_login',
            voter_name='Zack Othername',
            voter_email='zack@example.com',
        )
        self.voter_b.generate_password()
        self.voter_b.save()

        self.election.freeze()
        self.election_hash_before = self.election.hash

        ev = homomorphic.EncryptedVote.fromElectionAndAnswers(self.election, [[0]])
        vote_hash = ev.ld_object.hash.replace('/', '_')
        self.cast_vote = models.CastVote.objects.create(
            voter=self.voter_a,
            vote=ev,
            vote_hash=vote_hash,
            cast_at=datetime.datetime.utcnow(),
            verified_at=datetime.datetime.utcnow(),
        )
        self.voter_a.vote = ev
        self.voter_a.vote_hash = vote_hash
        self.voter_a.cast_at = self.cast_vote.cast_at
        self.voter_a.save()

    def _login_admin(self):
        self.client.get("/")
        session = self.client.session
        session['user'] = {'type': self.admin.user_type, 'user_id': self.admin.user_id}
        session.save()

    def test_open_election_serves_ciphertexts_and_identities_even_if_archived(self):
        # Archiving an open election does not close it and must not trigger either gate
        self.election.archived_at = datetime.datetime.utcnow() - datetime.timedelta(days=30)
        self.election.save()

        self.assertTrue(self.election.ballot_ciphertexts_public()[0])
        self.assertTrue(self.election.voter_identities_public()[0])

        voters_resp = self.client.get(f"/helios/elections/{self.election.uuid}/voters/")
        self.assertStatusCode(voters_resp, 200)
        voters_data = voters_resp.json()
        by_uuid = {v['uuid']: v for v in voters_data}
        self.assertEqual(by_uuid[self.voter_a.uuid]['name'], 'Alice Secretname')
        self.assertIn('voter_id_hash', by_uuid[self.voter_a.uuid])

        last_resp = self.client.get(f"/helios/elections/{self.election.uuid}/ballots/{self.voter_a.uuid}/last")
        self.assertStatusCode(last_resp, 200)
        self.assertIn('alpha', last_resp.content.decode('utf-8'))

        cv_resp = self.client.get(f"/helios/v/{self.cast_vote.vote_tinyhash}")
        self.assertContains(cv_resp, 'Alice Secretname')
        self.assertContains(cv_resp, 'castvote_content')

    def test_recently_closed_election_within_window_keeps_both_public(self):
        # Voting ended 4 days ago and results were released 1 day ago (within the 5-day window),
        # so the 5-day post-release audit window runs from result_released_at (until day 6).
        self.election.voting_ended_at = datetime.datetime.utcnow() - datetime.timedelta(days=4)
        self.election.result = [[1, 0]]
        self.election.result_released_at = datetime.datetime.utcnow() - datetime.timedelta(days=1)
        self.election.save()

        self.assertTrue(self.election.ballot_ciphertexts_public()[0])
        self.assertTrue(self.election.voter_identities_public()[0])

        last_resp = self.client.get(f"/helios/elections/{self.election.uuid}/ballots/{self.voter_a.uuid}/last")
        self.assertStatusCode(last_resp, 200)

        view_resp = self.client.get(f"/helios/elections/{self.election.uuid}/view")
        self.assertContains(view_resp, '/verifier/verify.html')

    def test_closed_legacy_election_past_cutoff_blocks_all_users_including_admins(self):
        named_voter_hash = self.voter_a.hash

        self.election.voting_ended_at = datetime.datetime.utcnow() - datetime.timedelta(days=7)
        self.election.result = [[1, 0]]
        self.election.result_released_at = datetime.datetime.utcnow() - datetime.timedelta(days=6)
        self.election.save()

        self.assertFalse(self.election.ballot_ciphertexts_public()[0])
        self.assertFalse(self.election.voter_identities_public()[0])

        # Election hash and vote hash are unchanged
        self.assertEqual(models.Election.objects.get(pk=self.election.pk).hash, self.election_hash_before)

        for as_admin in (False, True):
            if as_admin:
                self._login_admin()

            # 1. Ballot ciphertext JSON endpoints return 403
            for url in [
                f"/helios/elections/{self.election.uuid}/ballots/{self.voter_a.uuid}/last",
                f"/helios/elections/{self.election.uuid}/ballots/{self.voter_a.uuid}/all",
            ]:
                resp = self.client.get(url)
                self.assertStatusCode(resp, 403)
                self.assertNotIn('alpha', resp.content.decode('utf-8'))

            # 2. Cast-vote receipt pages hide both voter name and ciphertext while preserving tracker
            for url in [
                f"/helios/v/{self.cast_vote.vote_tinyhash}",
                f"/helios/vh/{self.cast_vote.vote_hash}",
            ]:
                resp = self.client.get(url)
                self.assertStatusCode(resp, 200)
                self.assertContains(resp, self.cast_vote.vote_hash)
                self.assertContains(resp, self.voter_a.uuid)
                self.assertNotContains(resp, 'Alice Secretname')
                self.assertNotContains(resp, 'castvote_content')
                self.assertNotContains(resp, 'alpha')

            # 3. /voters/ and /voters/<uuid> omit name, voter_id_hash, voter_type
            voters_resp = self.client.get(f"/helios/elections/{self.election.uuid}/voters/")
            self.assertStatusCode(voters_resp, 200)
            for v in voters_resp.json():
                self.assertEqual(set(v.keys()), {'election_uuid', 'uuid'})

            one_v_resp = self.client.get(f"/helios/elections/{self.election.uuid}/voters/{self.voter_a.uuid}")
            self.assertStatusCode(one_v_resp, 200)
            self.assertEqual(set(one_v_resp.json().keys()), {'election_uuid', 'uuid'})

            # 4. /ballots/ stays 200 with vote_hash intact, voter_hash matching redacted voter JSON
            ballots_resp = self.client.get(f"/helios/elections/{self.election.uuid}/ballots/")
            self.assertStatusCode(ballots_resp, 200)
            ballots = ballots_resp.json()
            self.assertEqual(len(ballots), 1)
            self.assertEqual(ballots[0]['vote_hash'], self.cast_vote.vote_hash)
            self.assertNotEqual(ballots[0]['voter_hash'], named_voter_hash)
            self.assertEqual(
                ballots[0]['voter_hash'],
                crypto_utils.hash_b64(one_v_resp.content.decode('utf-8')),
            )

            # 5. HTML /voters/list hides all PII even for admins, sorts by uuid, blocks name/email search oracle
            list_resp = self.client.get(f"/helios/elections/{self.election.uuid}/voters/list")
            self.assertStatusCode(list_resp, 200)
            body = list_resp.content.decode('utf-8')
            for forbidden in ('Alice Secretname', 'alice_login', 'alice@example.com', 'Zack Othername', 'zack_login'):
                self.assertNotIn(forbidden, body)
            # Sorted by uuid: voter_b (aaaaaaaa-...) appears before voter_a (bbbbbbbb-...)
            self.assertLess(body.index(self.voter_b.uuid), body.index(self.voter_a.uuid))

            # Name search must not reveal voter_a's tracker
            oracle_resp = self.client.get(f"/helios/elections/{self.election.uuid}/voters/list?q=Alice")
            self.assertNotContains(oracle_resp, self.cast_vote.vote_hash)
            # Searching by ballot tracker still works
            tracker_resp = self.client.get(
                f"/helios/elections/{self.election.uuid}/voters/list?{urlencode({'q': self.cast_vote.vote_hash[:12]})}"
            )
            self.assertContains(tracker_resp, self.cast_vote.vote_hash)

            # 6. CSV download omits PII and Vote Cast At even for admins, blocks name search
            csv_resp = self.client.get(f"/helios/elections/{self.election.uuid}/voters/download-csv")
            self.assertStatusCode(csv_resp, 200)
            csv_body = csv_resp.content.decode('utf-8')
            self.assertIn('Voter UUID,Smart Ballot Tracker', csv_body)
            self.assertNotIn('Vote Cast At', csv_body)
            for forbidden in ('Alice Secretname', 'alice_login', 'alice@example.com', 'Name', 'Login', 'Email Address'):
                self.assertNotIn(forbidden, csv_body)

            csv_oracle = self.client.get(f"/helios/elections/{self.election.uuid}/voters/download-csv?q=Alice")
            self.assertNotContains(csv_oracle, self.cast_vote.vote_hash)

            # 7. Election view hides verify.html link
            view_resp = self.client.get(f"/helios/elections/{self.election.uuid}/view")
            self.assertNotContains(view_resp, '/verifier/verify.html')

    def test_closure_timestamps_and_scheme_scoping(self):
        six_days_ago = datetime.datetime.utcnow() - datetime.timedelta(days=6)

        # Tallied but never released -> past cutoff
        self.election.tallying_started_at = six_days_ago
        self.election.save()
        self.assertFalse(self.election.ballot_ciphertexts_public()[0])
        self.assertFalse(self.election.voter_identities_public()[0])

        # Scheduled end passed, never tallied -> past cutoff
        self.election.tallying_started_at = None
        self.election.voting_ends_at = six_days_ago
        self.election.save()
        self.assertFalse(self.election.ballot_ciphertexts_public()[0])
        self.assertFalse(self.election.voter_identities_public()[0])

        # Extended into the future -> election is open again
        self.election.voting_extended_until = datetime.datetime.utcnow() + datetime.timedelta(days=1)
        self.election.save()
        self.assertTrue(self.election.ballot_ciphertexts_public()[0])
        self.assertTrue(self.election.voter_identities_public()[0])

        # Scheme scoping: 2011/01 is legacy, 2026/* EC schemes are unaffected
        self.election.result_released_at = six_days_ago
        self.election.datatype = '2011/01/Election'
        self.assertFalse(self.election.ballot_ciphertexts_public()[0])
        self.assertFalse(self.election.voter_identities_public()[0])

        self.election.datatype = '2026/p384/Election'
        self.assertTrue(self.election.ballot_ciphertexts_public()[0])
        self.assertTrue(self.election.voter_identities_public()[0])

        self.election.datatype = '2026/p521/Election'
        self.assertTrue(self.election.ballot_ciphertexts_public()[0])
        self.assertTrue(self.election.voter_identities_public()[0])

    def test_independent_cutoff_settings_and_disable(self):
        self.election.result_released_at = datetime.datetime.utcnow() - datetime.timedelta(days=6)
        self.election.save()

        # Identities withheld at 5 days while ciphertexts stay open at 30 days
        with self.settings(
            HELIOS_LEGACY_VOTER_IDENTITY_CUTOFF_DAYS=5,
            HELIOS_LEGACY_BALLOT_CIPHERTEXT_CUTOFF_DAYS=30,
        ):
            self.assertFalse(self.election.voter_identities_public()[0])
            self.assertTrue(self.election.ballot_ciphertexts_public()[0])
            self.assertStatusCode(
                self.client.get(f"/helios/elections/{self.election.uuid}/ballots/{self.voter_a.uuid}/last"),
                200,
            )
            voters = self.client.get(f"/helios/elections/{self.election.uuid}/voters/").json()
            self.assertEqual(set(voters[0].keys()), {'election_uuid', 'uuid'})

        # Disabling both via None re-allows access
        with self.settings(
            HELIOS_LEGACY_VOTER_IDENTITY_CUTOFF_DAYS=None,
            HELIOS_LEGACY_BALLOT_CIPHERTEXT_CUTOFF_DAYS=None,
        ):
            self.assertTrue(self.election.voter_identities_public()[0])
            self.assertTrue(self.election.ballot_ciphertexts_public()[0])

        # Cutoff of 0 enforces immediately upon closure
        with self.settings(
            HELIOS_LEGACY_VOTER_IDENTITY_CUTOFF_DAYS=0,
            HELIOS_LEGACY_BALLOT_CIPHERTEXT_CUTOFF_DAYS=0,
        ):
            self.election.result_released_at = datetime.datetime.utcnow()
            self.election.save()
            self.assertFalse(self.election.voter_identities_public()[0])
            self.assertFalse(self.election.ballot_ciphertexts_public()[0])

    def test_admin_cannot_bypass_via_release_extend_email_or_delete(self):
        self._login_admin()
        csrf = self.client.session['csrf_token']

        # H1: Re-releasing a result past cutoff returns 403 and does not reset result_released_at
        old_release = datetime.datetime.utcnow() - datetime.timedelta(days=10)
        self.election.result = [[1, 0]]
        self.election.result_released_at = old_release
        self.election.save()

        re_release_resp = self.client.post(
            f"/helios/elections/{self.election.uuid}/release_result",
            {'csrf_token': csrf},
        )
        self.assertStatusCode(re_release_resp, 403)
        self.election.refresh_from_db()
        self.assertEqual(self.election.result_released_at, old_release)
        self.assertFalse(self.election.ballot_ciphertexts_public()[0])
        self.assertFalse(self.election.voter_identities_public()[0])

        # H2: voters_email?voter_id=... cannot be used as a login/name oracle once identities are withheld
        email_get = self.client.get(
            f"/helios/elections/{self.election.uuid}/voters/email?voter_id={self.voter_a.voter_login_id}"
        )
        self.assertStatusCode(email_get, 403)
        self.assertNotIn('Alice Secretname', email_get.content.decode('utf-8'))
        email_missing = self.client.get(
            f"/helios/elections/{self.election.uuid}/voters/email?voter_id=nonexistent_login"
        )
        self.assertStatusCode(email_missing, 403)

        # M1 & L1: On a closed-by-schedule untallied election past cutoff, admin cannot extend or delete voters
        self.election.result = None
        self.election.result_released_at = None
        self.election.voting_ends_at = datetime.datetime.utcnow() - datetime.timedelta(days=10)
        self.election.save()

        tomorrow = (datetime.datetime.utcnow() + datetime.timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
        extend_resp = self.client.post(
            f"/helios/elections/{self.election.uuid}/extend",
            {'csrf_token': csrf, 'voting_extended_until': tomorrow},
        )
        self.assertStatusCode(extend_resp, 403)
        self.election.refresh_from_db()
        self.assertIsNone(self.election.voting_extended_until)
        self.assertFalse(self.election.voter_identities_public()[0])

        delete_resp = self.client.post(
            f"/helios/elections/{self.election.uuid}/voters/{self.voter_a.uuid}/delete",
            {'csrf_token': csrf},
        )
        self.assertStatusCode(delete_resp, 403)
        self.assertTrue(models.Voter.objects.filter(pk=self.voter_a.pk).exists())

        # /compute_tally cannot reopen gates on an election closed by schedule past cutoff
        tally_sched_resp = self.client.post(
            f"/helios/elections/{self.election.uuid}/compute_tally",
            {'csrf_token': csrf},
        )
        self.assertStatusCode(tally_sched_resp, 403)
        self.election.refresh_from_db()
        self.assertIsNone(self.election.tallying_started_at)
        self.assertFalse(self.election.ballot_ciphertexts_public()[0])
        self.assertFalse(self.election.voter_identities_public()[0])

        # /compute_tally cannot reset an old tallying_started_at past cutoff
        old_tally_start = datetime.datetime.utcnow() - datetime.timedelta(days=10)
        self.election.voting_ends_at = None
        self.election.tallying_started_at = old_tally_start
        self.election.save()
        tally_old_resp = self.client.post(
            f"/helios/elections/{self.election.uuid}/compute_tally",
            {'csrf_token': csrf},
        )
        self.assertStatusCode(tally_old_resp, 403)
        self.election.refresh_from_db()
        self.assertEqual(self.election.tallying_started_at, old_tally_start)

        # Within the window, re-POSTing /compute_tally preserves existing tallying_started_at instead of resetting it
        recent_tally_start = datetime.datetime.utcnow() - datetime.timedelta(days=3)
        self.election.tallying_started_at = recent_tally_start
        self.election.save()
        tally_recent_resp = self.client.post(
            f"/helios/elections/{self.election.uuid}/compute_tally",
            {'csrf_token': csrf},
        )
        self.assertStatusCode(tally_recent_resp, 302)
        self.election.refresh_from_db()
        self.assertEqual(self.election.tallying_started_at, recent_tally_start)

        # H1: Releasing results on a long-closed tallied election must NOT reopen either gate
        self.election.voting_ended_at = datetime.datetime.utcnow() - datetime.timedelta(days=365)
        self.election.tallying_started_at = datetime.datetime.utcnow() - datetime.timedelta(days=365)
        self.election.result = [[1, 0]]
        self.election.result_released_at = None
        self.election.save()
        self.assertFalse(self.election.ballot_ciphertexts_public()[0])
        self.assertFalse(self.election.voter_identities_public()[0])

        late_release_resp = self.client.post(
            f"/helios/elections/{self.election.uuid}/release_result",
            {'csrf_token': csrf},
        )
        self.assertStatusCode(late_release_resp, 302)
        self.election.refresh_from_db()
        self.assertIsNotNone(self.election.result_released_at)
        # Gates remain strictly closed even after the late release
        self.assertFalse(self.election.ballot_ciphertexts_public()[0])
        self.assertFalse(self.election.voter_identities_public()[0])
        self.assertStatusCode(
            self.client.get(f"/helios/elections/{self.election.uuid}/ballots/{self.voter_a.uuid}/last"),
            403,
        )

        # M1: /extend is blocked even INSIDE the 5-day grace window once voting has stopped
        self.election.voting_ended_at = None
        self.election.tallying_started_at = None
        self.election.result = None
        self.election.result_released_at = None
        self.election.voting_ends_at = datetime.datetime.utcnow() - datetime.timedelta(days=4, hours=23)
        self.election.save()
        self.assertTrue(self.election.ballot_ciphertexts_public()[0])
        extend_grace_resp = self.client.post(
            f"/helios/elections/{self.election.uuid}/extend",
            {'csrf_token': csrf, 'voting_extended_until': tomorrow},
        )
        self.assertStatusCode(extend_grace_resp, 403)
        self.election.refresh_from_db()
        self.assertIsNone(self.election.voting_extended_until)

        # L2: Starting tally inside the grace window does not reset earliest closure timestamp
        self.election.tallying_started_at = datetime.datetime.utcnow()
        self.election.save()
        # With voting_ends_at 4d23h ago and cutoff 5d, effective closed_at is still voting_ends_at (not now)
        now = datetime.datetime.utcnow()
        self.assertEqual(self.election._legacy_closed_at(now, 5), self.election.voting_ends_at)

        # M2: /voters/upload is blocked past cutoff on a closed-by-schedule untallied election
        self.election.tallying_started_at = None
        self.election.voting_ends_at = datetime.datetime.utcnow() - datetime.timedelta(days=10)
        self.election.save()
        upload_get = self.client.get(f"/helios/elections/{self.election.uuid}/voters/upload")
        self.assertStatusCode(upload_get, 403)

        # L1: /log/download-csv redacts deleted voter identities (including spaces) once identities are withheld
        self.election.append_log("Voter password/alice@example.com and their vote were removed after election was frozen")
        self.election.append_log("Voter ldap/Alice Smith removed after election was frozen")
        self.election.append_log("Voter file added")
        log_resp = self.client.get(f"/helios/elections/{self.election.uuid}/log/download-csv")
        self.assertStatusCode(log_resp, 200)
        log_csv = log_resp.content.decode('utf-8')
        self.assertNotIn('alice@example.com', log_csv)
        self.assertNotIn('Alice', log_csv)
        self.assertNotIn('Smith', log_csv)
        self.assertIn('Voter [redacted] and their vote were removed after election was frozen', log_csv)
        self.assertIn('Voter [redacted] removed after election was frozen', log_csv)
        self.assertIn('Voter file added', log_csv)

        # Fallback: encrypted_tally with no pre-release closure timestamps keeps created_at even after result_released_at
        old_created = datetime.datetime.utcnow() - datetime.timedelta(days=365)
        models.Election.objects.filter(pk=self.election.pk).update(created_at=old_created)
        self.election.refresh_from_db()
        self.election.voting_ends_at = None
        self.election.voting_extended_until = None
        self.election.voting_ended_at = None
        self.election.tallying_started_at = None
        self.election.result = [[1, 0]]
        self.election.result_released_at = None
        self.election.save()
        self.election.compute_tally()
        self.election.refresh_from_db()
        self.assertFalse(self.election.ballot_ciphertexts_public()[0])
        self.assertFalse(self.election.voter_identities_public()[0])

        fallback_release_resp = self.client.post(
            f"/helios/elections/{self.election.uuid}/release_result",
            {'csrf_token': csrf},
        )
        self.assertStatusCode(fallback_release_resp, 302)
        self.election.refresh_from_db()
        self.assertIsNotNone(self.election.result_released_at)
        self.assertFalse(self.election.ballot_ciphertexts_public()[0])
        self.assertFalse(self.election.voter_identities_public()[0])

        # L4: Bulk /voters/email preview does not leak first voter's voter_type
        bulk_email_resp = self.client.get(f"/helios/elections/{self.election.uuid}/voters/email")
        self.assertStatusCode(bulk_email_resp, 200)
        self.assertNotIn('Your voter ID: <VOTER_LOGIN_ID>', bulk_email_resp.content.decode('utf-8'))

        # M3: Site-admin /helios/stats/user-search omits closed legacy elections from elections_as_voter
        self.admin.admin_p = True
        self.admin.save()
        models.Voter.objects.create(
            uuid=str(uuid.uuid4()),
            election=self.election,
            user=self.admin,
            voter_login_id=self.admin.user_id,
            voter_name=self.admin.name,
            voter_email=self.admin.user_id,
        )
        stats_resp = self.client.get(f"/helios/stats/user-search?q={self.admin.user_id}")
        self.assertStatusCode(stats_resp, 200)
        self.assertEqual(len(stats_resp.context['users_with_elections']), 1)
        voter_election_uuids = [e.uuid for e in stats_resp.context['users_with_elections'][0]['elections_as_voter']]
        self.assertNotIn(self.election.uuid, voter_election_uuids)

    def test_unfrozen_draft_with_stale_voting_ends_at_is_not_gated(self):
        # M2: An unfrozen draft with a past scheduled end date must not hide voters from the admin
        draft = models.Election.objects.create(
            uuid=str(uuid.uuid4()),
            short_name='test-stale-draft',
            name='Stale Draft',
            description='Unfrozen draft',
            admin=self.admin,
            voting_ends_at=datetime.datetime.utcnow() - datetime.timedelta(days=20),
            frozen_at=None,
        )
        self.assertTrue(draft.voter_identities_public()[0])
        self.assertTrue(draft.ballot_ciphertexts_public()[0])

    def test_2011_01_election_http_redaction(self):
        # L4: HTTP-level check for 2011/01/Election voter redaction
        self.election.datatype = '2011/01/Election'
        self.election.result_released_at = datetime.datetime.utcnow() - datetime.timedelta(days=10)
        self.election.save()

        voters_resp = self.client.get(f"/helios/elections/{self.election.uuid}/voters/")
        self.assertStatusCode(voters_resp, 200)
        for v in voters_resp.json():
            self.assertEqual(set(v.keys()), {'election_uuid', 'uuid', 'a'})

        one_resp = self.client.get(f"/helios/elections/{self.election.uuid}/voters/{self.voter_a.uuid}")
        self.assertStatusCode(one_resp, 200)
        self.assertEqual(set(one_resp.json().keys()), {'election_uuid', 'uuid', 'a'})

        last_resp = self.client.get(f"/helios/elections/{self.election.uuid}/ballots/{self.voter_a.uuid}/last")
        self.assertStatusCode(last_resp, 403)


class LegacyFixtureDefaultProtectionTests(TestCase):
    """The 2010 legacy fixture election is automatically protected under default settings."""
    fixtures = ['legacy-data.json']

    def test_2010_legacy_election_redacts_voters_and_blocks_ciphertexts(self):
        election = models.Election.objects.all()[0]
        voters_resp = self.client.get(f"/helios/elections/{election.uuid}/voters/")
        self.assertEqual(voters_resp.status_code, 200)
        voters = voters_resp.json()
        self.assertGreater(len(voters), 0)
        for v in voters:
            self.assertEqual(set(v.keys()), {'election_uuid', 'uuid'})

        last_resp = self.client.get(f"/helios/elections/{election.uuid}/ballots/{voters[0]['uuid']}/last")
        self.assertEqual(last_resp.status_code, 403)
