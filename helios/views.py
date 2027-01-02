# -*- coding: utf-8 -*-
"""
Helios Django Views

Ben Adida (ben@adida.net)
"""

import base64
import datetime
import json
import logging
import os
import re
import uuid
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction, IntegrityError
from django.http import HttpResponse, Http404, HttpResponseRedirect, HttpResponseForbidden, HttpResponseBadRequest
from django.urls import reverse
from django.views.decorators.http import require_http_methods

import helios_auth.url_names as helios_auth_urls
from helios import utils, VOTERS_EMAIL, VOTERS_UPLOAD, url_names
from helios_auth import views as auth_views
from helios_auth.auth_systems import AUTH_SYSTEMS, can_list_categories
from helios_auth.models import AuthenticationExpired
from helios_auth.security import check_csrf, login_required, get_user, save_in_session_across_logouts
from helios_auth.utils import same_site_path
from . import datatypes
from . import forms
from . import tasks
from .crypto import algs, ec as crypto_ec, electionalgs, elgamal
from .crypto import utils as cryptoutils
from .models import User, Election, CastVote, Voter, VoterFile, Trustee, AuditedBallot, TallyDecryptionError
from .security import (election_view, election_admin,
                       trustee_check, set_logged_in_trustee,
                       can_create_election, user_can_see_election, get_voter,
                       user_can_admin_election, user_can_feature_election)
from .view_utils import SUCCESS, FAILURE, return_json, render_template, render_text_template
from .workflows import homomorphic

# Parameters for everything
ELGAMAL_PARAMS = elgamal.Cryptosystem()

# trying new ones from OlivierP
ELGAMAL_PARAMS.p = 16328632084933010002384055033805457329601614771185955389739167309086214800406465799038583634953752941675645562182498120750264980492381375579367675648771293800310370964745767014243638518442553823973482995267304044326777047662957480269391322789378384619428596446446984694306187644767462460965622580087564339212631775817895958409016676398975671266179637898557687317076177218843233150695157881061257053019133078545928983562221396313169622475509818442661047018436264806901023966236718367204710755935899013750306107738002364137917426595737403871114187750804346564731250609196846638183903982387884578266136503697493474682071
ELGAMAL_PARAMS.q = 61329566248342901292543872769978950870633559608669337131139375508370458778917
ELGAMAL_PARAMS.g = 14887492224963187634282421537186040801304008017743492304481737382571933937568724473847106029915040150784031882206090286938661464458896494215273989547889201144857352611058572236578734319505128042602372864570426550855201448111746579871811249114781674309062693442442368697449970648232621880001709535143047913661432883287150003429802392229361583608686643243349727791976247247948618930423866180410558458272606627111270040091203073580238905303994472202930783207472394578498507764703191288249547659899997131166130259700604433891232298182348403175947450284433411265966789131024573629546048637848902243503970966798589660808533

# object ready for serialization
ELGAMAL_PARAMS_LD_OBJECT = datatypes.LDObject.instantiate(ELGAMAL_PARAMS, datatype='legacy/EGParams')

# single election server? Load the single electionfrom models import Election
from django.conf import settings

def get_election_url(election):
  return settings.URL_HOST + reverse(url_names.ELECTION_SHORTCUT, args=[election.short_name])

def get_election_badge_url(election):
  return settings.URL_HOST + reverse(url_names.election.ELECTION_BADGE, args=[election.uuid])

def get_election_govote_url(election):
  return settings.URL_HOST + reverse(url_names.ELECTION_SHORTCUT_VOTE, args=[election.short_name])

def get_castvote_url(cast_vote):
  return settings.URL_HOST + reverse(url_names.CAST_VOTE_SHORTCUT, args=[cast_vote.vote_tinyhash])


##
## remote auth utils

def user_reauth(request, user):
  # FIXME: should we be wary of infinite redirects here, and
  # add a parameter to prevent it? Maybe.
  login_url = "%s%s?%s" % (settings.SECURE_URL_HOST,
                           reverse(helios_auth_urls.AUTH_START, args=[user.user_type]),
                           urlencode({'return_url':
                                               request.get_full_path()}))
  return HttpResponseRedirect(login_url)

## 
## simple admin for development
##
def admin_autologin(request):
  if "localhost" not in settings.URL_HOST and "127.0.0.1" not in settings.URL_HOST:
    raise Http404
  
  users = User.objects.filter(admin_p=True)
  if len(users) == 0:
    return HttpResponse("no admin users!")

  if len(users) == 0:
    return HttpResponse("no users!")

  user = users[0]
  request.session['user'] = {'type' : user.user_type, 'user_id' : user.user_id}
  return HttpResponseRedirect("/")

##
## General election features
##

@return_json
def election_params(request):
  return ELGAMAL_PARAMS_LD_OBJECT.toJSONDict()

def election_verifier(request):
  return render_template(request, "tally_verifier")

def election_single_ballot_verifier(request):
  return render_template(request, "ballot_verifier")

def election_shortcut(request, election_short_name):
  election = Election.get_by_short_name(election_short_name)
  if election:
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))
  else:
    raise Http404

# a hidden view behind the shortcut that performs the actual perm check
@election_view()
def _election_vote_shortcut(request, election):
  vote_url = "%s/booth/vote.html?%s" % (settings.SECURE_URL_HOST, urlencode({'election_url' : reverse(url_names.election.ELECTION_HOME, args=[election.uuid])}))
  
  test_cookie_url = "%s?%s" % (reverse(url_names.COOKIE_TEST), urlencode({'continue_url' : vote_url}))

  return HttpResponseRedirect(test_cookie_url)
  
def election_vote_shortcut(request, election_short_name):
  election = Election.get_by_short_name(election_short_name)
  if election:
    if not election.voting_has_started():
      return render_template(request, 'election_not_started', {'election': election})      
    if election.voting_has_stopped():
      return render_template(request, 'election_tallied', {'election': election})      
    return _election_vote_shortcut(request, election_uuid=election.uuid)
  else:
    raise Http404

@election_view()
def _castvote_shortcut_by_election(request, election, cast_vote):
  ciphertexts_public, _ = election.ballot_ciphertexts_public()
  identities_public, _ = election.voter_identities_public()
  vote_content = cast_vote.vote.toJSON() if ciphertexts_public else None
  return render_template(request, 'castvote', {
      'cast_vote': cast_vote,
      'vote_content': vote_content,
      'ballot_ciphertexts_public': ciphertexts_public,
      'voter_identities_public': identities_public,
      'the_voter': cast_vote.voter,
      'election': election,
  })
  
def castvote_shortcut(request, vote_tinyhash):
  try:
    cast_vote = CastVote.objects.get(vote_tinyhash = vote_tinyhash)
  except CastVote.DoesNotExist:
    raise Http404

  return _castvote_shortcut_by_election(request, election_uuid = cast_vote.voter.election.uuid, cast_vote=cast_vote)

def castvote_fullhash_shortcut(request, vote_hash):
  try:
    cast_vote = CastVote.objects.get(vote_hash = vote_hash)
  except CastVote.DoesNotExist:
    raise Http404

  return _castvote_shortcut_by_election(request, election_uuid = cast_vote.voter.election.uuid, cast_vote=cast_vote)

@trustee_check
def trustee_keygenerator(request, election, trustee):
  """
  A key generator with the current params, like the trustee home but without a specific election.
  """
  if election.frozen_at:
    return HttpResponseForbidden("the election is frozen, so trustee keys can no longer be changed")

  eg_params_json = utils.to_json(ELGAMAL_PARAMS_LD_OBJECT.toJSONDict())

  return render_template(request, "election_keygenerator", {'eg_params_json': eg_params_json, 'election': election, 'trustee': trustee})

@login_required
def elections_administered(request):
  if not can_create_election(request):
    return HttpResponseForbidden('only an administrator has elections to administer')
  
  user = get_user(request)
  elections = Election.get_by_user_as_admin(user)
  
  return render_template(request, "elections_administered", {'elections': elections})

@login_required
def elections_voted(request):
  user = get_user(request)
  elections = Election.get_by_user_as_voter(user)
  
  return render_template(request, "elections_voted", {'elections': elections})
    

@login_required
def election_new(request):
  if not can_create_election(request):
    return HttpResponseForbidden('only an administrator can create an election')
    
  error = None
  
  user = get_user(request)

  if request.method == "GET":
    election_form = forms.ElectionForm(initial={'private_p': settings.HELIOS_PRIVATE_DEFAULT,
                                                'help_email': user.info.get("email", '')})
  else:
    check_csrf(request)
    election_form = forms.ElectionForm(request.POST)
    
    if election_form.is_valid():
      # create the election obj
      election_params = dict(election_form.cleaned_data)
      
      # is the short name valid
      if utils.urlencode(election_params['short_name']) == election_params['short_name']:
        election_params['uuid'] = str(uuid.uuid4())
        election_params['cast_url'] = settings.SECURE_URL_HOST + reverse(one_election_cast, args=[election_params['uuid']])
      
        # registration starts closed
        election_params['openreg'] = False
        election_params['datatype'] = settings.HELIOS_DEFAULT_ELECTION_DATATYPE

        user = get_user(request)
        election_params['admin'] = user
        try:
          election = Election.objects.create(**election_params)
          election.generate_trustee(election.get_cryptosystem(ELGAMAL_PARAMS))
          return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))
        except IntegrityError:
          error = "An election with short name %s already exists" % election_params['short_name']
      else:
        error = "No special characters allowed in the short name."
    
  return render_template(request, "election_new", {'election_form': election_form, 'error': error})
  
@election_admin(frozen=False)
def one_election_edit(request, election):

  error = None
  RELEVANT_FIELDS = ['short_name', 'name', 'description', 'use_voter_aliases', 'election_type', 'private_p', 'help_email', 'randomize_answer_order', 'voting_starts_at', 'voting_ends_at']
  # RELEVANT_FIELDS += ['use_advanced_audit_features']

  if settings.ALLOW_ELECTION_INFO_URL:
    RELEVANT_FIELDS += ['election_info_url']
  
  if request.method == "GET":
    values = {}
    for attr_name in RELEVANT_FIELDS:
      values[attr_name] = getattr(election, attr_name)
    election_form = forms.ElectionForm(values)
  else:
    check_csrf(request)
    election_form = forms.ElectionForm(request.POST)
    
    if election_form.is_valid():
      clean_data = election_form.cleaned_data
      for attr_name in RELEVANT_FIELDS:
        setattr(election, attr_name, clean_data[attr_name])
      try:
        election.save()
        return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))
      except IntegrityError:
        error = "An election with short name %s already exists" % clean_data['short_name']

  return render_template(request, "election_edit", {'election_form' : election_form, 'election' : election, 'error': error})

@election_admin(frozen=False)
def one_election_schedule(request, election):
  return HttpResponse("foo")

@election_admin()
def one_election_extend(request, election):
  if (
      election.tallying_started_at
      or election.encrypted_tally
      or (election.is_legacy_crypto() and election.frozen_at and election.voting_has_stopped())
      or not election.ballot_ciphertexts_public()[0]
      or not election.voter_identities_public()[0]
  ):
    return HttpResponseForbidden("Voting can no longer be extended for this closed election.")

  if request.method == "GET":
    election_form = forms.ElectionTimeExtensionForm({'voting_extended_until': election.voting_extended_until})
  else:
    check_csrf(request)
    election_form = forms.ElectionTimeExtensionForm(request.POST)

    if election_form.is_valid():
      clean_data = election_form.cleaned_data
      election.voting_extended_until = clean_data['voting_extended_until']
      election.save()
        
      return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))
  
  return render_template(request, "election_extend", {'election_form' : election_form, 'election' : election})

@election_view()
@return_json
def one_election(request, election):
  if not election:
    raise Http404
  return election.toJSONDict(complete=True)

@election_view()
@return_json
def one_election_meta(request, election):
  if not election:
    raise Http404
  return election.metadata

@election_view()
def election_badge(request, election):
  election_url = get_election_url(election)
  params = {'election': election, 'election_url': election_url}
  for option_name in ['show_title', 'show_vote_link']:
    params[option_name] = (request.GET.get(option_name, '1') == '1')
  return render_template(request, "election_badge", params)

@election_view()
def one_election_view(request, election):
  user = get_user(request)
  admin_p = user_can_admin_election(user, election)
  can_feature_p = user_can_feature_election(user, election)
  
  notregistered = False
  eligible_p = True
  
  election_url = get_election_url(election)
  election_badge_url = get_election_badge_url(election)
  status_update_message = None

  vote_url = "%s/booth/vote.html?%s" % (settings.SECURE_URL_HOST, urlencode({'election_url' : reverse(url_names.election.ELECTION_HOME, args=[election.uuid])}))

  test_cookie_url = "%s?%s" % (reverse(url_names.COOKIE_TEST), urlencode({'continue_url' : vote_url}))
  
  if user:
    voter = Voter.get_by_election_and_user(election, user)
    
    if not voter:
      try:
        eligible_p = _check_eligibility(election, user)
      except AuthenticationExpired:
        return user_reauth(request, user)
      notregistered = True
  else:
    voter = get_voter(request, user, election)

  if voter:
    # cast any votes?
    votes = CastVote.get_by_voter(voter)
  else:
    votes = None

  # status update message?
  if election.openreg:
    if election.voting_has_started:
      status_update_message = "Vote in %s" % election.name
    else:
      status_update_message = "Register to vote in %s" % election.name

  # result!
  if election.result:
    status_update_message = "Results are in for %s" % election.name
  
  trustees = Trustee.get_by_election(election)

  # should we show the result?
  show_result = election.result_released_at or (election.result and admin_p)
  ballot_ciphertexts_public, _ = election.ballot_ciphertexts_public()

  return render_template(request, 'election_view',
                         {'election' : election, 'trustees': trustees, 'admin_p': admin_p, 'user': user,
                          'voter': voter, 'votes': votes, 'notregistered': notregistered, 'eligible_p': eligible_p,
                          'can_feature_p': can_feature_p, 'election_url' : election_url, 
                          'vote_url': vote_url, 'election_badge_url' : election_badge_url,
                          'show_result': show_result,
                          'ballot_ciphertexts_public': ballot_ciphertexts_public,
                          'test_cookie_url': test_cookie_url})

def test_cookie(request):
  # the link to this page always carries continue_url; without it there is
  # nowhere to continue to, so send the visitor home rather than 500
  continue_url = request.GET.get('continue_url')
  if not continue_url:
    return HttpResponseRedirect(settings.SECURE_URL_HOST + "/")
  request.session.set_test_cookie()
  next_url = "%s?%s" % (reverse(url_names.COOKIE_TEST_2), urlencode({'continue_url': continue_url}))
  return HttpResponseRedirect(settings.SECURE_URL_HOST + next_url)  

def test_cookie_2(request):
  continue_url = request.GET.get('continue_url')
  if not continue_url:
    return HttpResponseRedirect(settings.SECURE_URL_HOST + "/")

  if not request.session.test_cookie_worked():
    return HttpResponseRedirect(settings.SECURE_URL_HOST + ("%s?%s" % (reverse(url_names.COOKIE_NO), urlencode({'continue_url': continue_url}))))

  request.session.delete_test_cookie()
  return HttpResponseRedirect(continue_url)  

def nocookies(request):
  continue_url = request.GET.get('continue_url')
  if not continue_url:
    return HttpResponseRedirect(settings.SECURE_URL_HOST + "/")
  retest_url = "%s?%s" % (reverse(url_names.COOKIE_TEST), urlencode({'continue_url' : continue_url}))
  return render_template(request, 'nocookies', {'retest_url': retest_url})

##
## Trustees and Public Key
##
## As of July 2009, there are always trustees for a Helios election: one trustee is acceptable, for simple elections.
##
@election_view()
@return_json
def list_trustees(request, election):
  trustees = Trustee.get_by_election(election)
  return [t.toJSONDict(complete=True) for t in trustees]
  
@election_view()
def list_trustees_view(request, election):
  trustees = Trustee.get_by_election(election)
  user = get_user(request)
  admin_p = user_can_admin_election(user, election)
  
  return render_template(request, 'list_trustees', {'election': election, 'trustees': trustees, 'admin_p':admin_p})
  
@election_admin(frozen=False)
def new_trustee(request, election):
  if request.method == "GET":
    return render_template(request, 'new_trustee', {'election' : election})
  else:
    check_csrf(request)
    # get the public key and the hash, and add it
    name = request.POST['name']
    email = request.POST['email']

    # an election has at most one trustee per email address (unique_together),
    # so tell the admin rather than failing on the database constraint
    if Trustee.objects.filter(election = election, email = email).exists():
      return render_template(request, 'new_trustee', {
          'election' : election, 'name' : name, 'email' : email,
          'error' : 'There is already a trustee with that email address for this election.'})

    trustee = Trustee(uuid = str(uuid.uuid4()), election = election, name=name, email=email)
    trustee.save()
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_TRUSTEES_VIEW, args=[election.uuid]))

@election_admin(frozen=False)
def new_trustee_helios(request, election):
  """
  Make Helios a trustee of the election
  """
  check_csrf(request)

  election.generate_trustee(election.get_cryptosystem(ELGAMAL_PARAMS))
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_TRUSTEES_VIEW, args=[election.uuid]))
  
@election_admin(frozen=False)
def delete_trustee(request, election):
  check_csrf(request)

  trustee = Trustee.get_by_election_and_uuid(election, request.POST['uuid'])
  trustee.delete()
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_TRUSTEES_VIEW, args=[election.uuid]))

##
## Election Administrators Management
##

@election_admin()
def election_admin_list(request, election):
  """
  List all administrators for an election.
  """
  user = get_user(request)
  # Get all admins: the creator plus any additional admins
  additional_admins = list(election.admins.all())

  return render_template(request, 'election_admins', {
    'election': election,
    'admin': election.admin,
    'additional_admins': additional_admins,
    'current_user': user,
  })

@election_admin()
def election_admin_add(request, election):
  """
  Add a new administrator to an election.
  GET: show form to add admin
  POST: add the admin (may show selection if multiple users match)
  """
  if request.method == "GET":
    return render_template(request, 'election_admin_add', {'election': election})
  else:
    check_csrf(request)
    email = request.POST.get('email', '').strip()

    if not email:
      return render_template(request, 'election_admin_add', {
        'election': election,
        'error': 'Please enter an email address.'
      })

    # Check if a specific auth type was selected (when multiple users have same email)
    selected_auth_type = request.POST.get('auth_type', '').strip()
    if selected_auth_type:
      try:
        new_admin = User.objects.get(user_id=email, user_type=selected_auth_type)
      except User.DoesNotExist:
        raise Http404("User not found")
    else:
      # Find users by email - they must have logged in to Helios at least once
      # Note: same email can exist across multiple auth systems (google, facebook, etc.)
      matching_users = list(User.objects.filter(user_id=email))

      if not matching_users:
        return render_template(request, 'election_admin_add', {
          'election': election,
          'error': 'No user found with that email. They must log in to Helios at least once before being added as an administrator.'
        })

      if len(matching_users) > 1:
        # Multiple users with same email - let admin choose
        return render_template(request, 'election_admin_add', {
          'election': election,
          'matching_users': matching_users,
          'email': email,
        })

      new_admin = matching_users[0]

    # Check if already the creator
    if new_admin == election.admin:
      return render_template(request, 'election_admin_add', {
        'election': election,
        'error': 'This user is already the election creator.'
      })

    # Check if already an admin
    if election.admins.filter(pk=new_admin.pk).exists():
      return render_template(request, 'election_admin_add', {
        'election': election,
        'error': 'This user is already an administrator.'
      })

    # Add the new admin
    election.admins.add(new_admin)
    election.append_log("Administrator %s (%s) added" % (new_admin.user_id, new_admin.user_type))

    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_ADMINS_LIST, args=[election.uuid]))

@election_admin()
def election_admin_remove(request, election):
  """
  Remove an administrator from an election.
  GET: show confirmation form
  POST: remove the admin
  """
  user_email = request.GET.get('email') or request.POST.get('email')
  user_type = request.GET.get('user_type') or request.POST.get('user_type')
  current_user = get_user(request)

  if not user_email or not user_type:
    raise Http404("No user specified")

  try:
    admin_to_remove = User.objects.get(user_id=user_email, user_type=user_type)
  except User.DoesNotExist:
    raise Http404("User not found")

  # Cannot remove the original creator
  if admin_to_remove == election.admin:
    return HttpResponseForbidden("Cannot remove the election creator.")

  # Cannot remove yourself
  if admin_to_remove == current_user:
    return HttpResponseForbidden("You cannot remove yourself as an administrator.")

  # Check if this user is actually an admin
  if not election.admins.filter(pk=admin_to_remove.pk).exists():
    raise Http404("User is not an administrator of this election")

  if request.method == "GET":
    return render_template(request, 'election_admin_remove', {
      'election': election,
      'admin_to_remove': admin_to_remove,
    })
  else:
    check_csrf(request)
    election.admins.remove(admin_to_remove)
    election.append_log("Administrator %s (%s) removed" % (admin_to_remove.user_id, admin_to_remove.user_type))

    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_ADMINS_LIST, args=[election.uuid]))

def trustee_login(request, election_short_name, trustee_email, trustee_secret):
  election = Election.get_by_short_name(election_short_name)
  if election:
    trustee = Trustee.get_by_election_and_email(election, trustee_email)
    
    if trustee:
      if trustee.secret == trustee_secret:
        set_logged_in_trustee(request, trustee)
        return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_TRUSTEE_HOME, args=[election.uuid, trustee.uuid]))
    # bad secret or no such trustee
    raise Http404("Trustee not recognized.")
  raise Http404("No election {} found.".format(election_short_name))

@election_admin()
def trustee_send_url(request, election, trustee_uuid):
  check_csrf(request)

  trustee = Trustee.get_by_election_and_uuid(election, trustee_uuid)

  url = settings.SECURE_URL_HOST + reverse(url_names.TRUSTEE_LOGIN, args=[election.short_name, trustee.email, trustee.secret])
  
  body = """

You are a trustee for %s.

Your trustee dashboard is at

  %s
  
--
Helios  
""" % (election.name, url)

  utils.send_email(settings.SERVER_EMAIL, ["%s <%s>" % (trustee.name, trustee.email)], 'your trustee homepage for %s' % election.name, body)

  logging.info("URL %s " % url)
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_TRUSTEES_VIEW, args = [election.uuid]))

@trustee_check
def trustee_home(request, election, trustee):
  return render_template(request, 'trustee_home', {'election': election, 'trustee':trustee})
  
@trustee_check
def trustee_check_sk(request, election, trustee):
  return render_template(request, 'trustee_check_sk', {'election': election, 'trustee':trustee})
  
@trustee_check
def trustee_upload_pk(request, election, trustee):
  if request.method == "POST":
    check_csrf(request)

    if election.frozen_at:
      return HttpResponseForbidden("the election is frozen, so trustee keys can no longer be changed")

    # get the public key and the hash, and add it
    try:
      public_key_and_proof = utils.from_json(request.POST['public_key_json'])
      if not isinstance(public_key_and_proof, dict):
        raise ValueError("public_key_json must be a JSON object")
      if election.is_ec:
        trustee.public_key = crypto_ec.ECPublicKey.from_dict(
          public_key_and_proof['public_key'], expected_curve=election.curve
        )
        trustee.pok = crypto_ec.ECDLogProof.from_dict(
          public_key_and_proof['pok'], curve=election.curve
        )
        if not trustee.public_key.verify_sk_proof(trustee.pok, election_uuid=election.uuid, trustee_uuid=trustee.uuid):
          raise ValueError("bad pok for this public key")
      else:
        trustee.public_key = algs.EGPublicKey.fromJSONDict(public_key_and_proof['public_key'])
        trustee.pok = algs.DLogProof.fromJSONDict(public_key_and_proof['pok'])

        # verify the pok
        if not trustee.public_key.verify_sk_proof(trustee.pok, algs.DLog_challenge_generator):
          raise ValueError("bad pok for this public key")
    except Exception as e:
      logging.warning("invalid trustee pk upload for trustee %s: %s: %s" % (trustee.uuid, type(e).__name__, e))
      return HttpResponseBadRequest("Invalid public key or proof of knowledge.")
    
    trustee.public_key_hash = cryptoutils.hash_b64(utils.to_json(trustee.public_key.toJSONDict()))

    with transaction.atomic():
      # once the election is frozen, its public key is fixed from the trustees'
      # keys and votes are encrypted under it: a new trustee key couldn't decrypt them.
      # Check under the same row lock freeze takes, so the two can't interleave.
      if Election.objects.select_for_update().get(pk=election.pk).frozen_at:
        return HttpResponseForbidden("the election is frozen, so trustee keys can no longer be changed")

      trustee.save()
    
    # send a note to admin
    try:
      election.admin.send_message("%s - trustee pk upload" % election.name, "trustee %s (%s) uploaded a pk." % (trustee.name, trustee.email))
    except:
      # oh well, no message sent
      pass
    
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_TRUSTEE_HOME, args=[election.uuid, trustee.uuid]))

##
## Ballot Management
##

@election_view()
@return_json
def get_randomness(request, election):
  """
  get some randomness to sprinkle into the sjcl entropy pool
  """
  return {
    "randomness" : base64.b64encode(os.urandom(32)).decode('utf-8')
  }

def _validate_ec_ballot_shape(parsed_vote, election):
  """
  Validate a parsed EC ballot dict's answer/choice/proof counts against election.questions
  before decoding any curve points, preventing CPU exhaustion on oversized payloads.
  """
  if not isinstance(parsed_vote, dict) or not isinstance(parsed_vote.get('answers'), list):
    raise ValueError("invalid ballot shape")
  questions = election.questions or []
  if len(parsed_vote['answers']) != len(questions):
    raise ValueError("answer count mismatch")
  for ans, q in zip(parsed_vote['answers'], questions):
    if not isinstance(ans, dict):
      raise ValueError("invalid answer")
    choices = ans.get('choices')
    ind_proofs = ans.get('individual_proofs')
    num_answers = len(q['answers'])
    if not isinstance(choices, list) or not isinstance(ind_proofs, list):
      raise ValueError("invalid choices/proofs")
    if len(choices) != num_answers or len(ind_proofs) != num_answers:
      raise ValueError("choice count mismatch")
    if (ans.get('overall_proof') is None) != (q['max'] is None):
      raise ValueError("overall_proof mismatch")


def _canonical_ec_ballot_json(ld_vote):
  """
  The single accepted wire encoding of an EC ballot: compact, sorted-key JSON,
  byte-identical to the booth's HELIOS_EC.compactSortedJSON.
  """
  return json.dumps(ld_vote.toDict(complete=True), sort_keys=True, separators=(',', ':'))


@election_view(frozen=True)
def post_audited_ballot(request, election):
  if request.method == "POST":
    raw_vote = request.POST['audited_ballot']
    if election.is_ec:
      vote_datatype = election.datatype.replace('Election', 'EncryptedVote')
      try:
        parsed_vote = utils.from_json(raw_vote)
        _validate_ec_ballot_shape(parsed_vote, election)
        ld_vote = datatypes.LDObject.fromDict(parsed_vote, type_hint=vote_datatype)
        if ld_vote is None:
          raise ValueError("empty audited ballot")
      except Exception:
        return HttpResponseBadRequest("Invalid audited ballot.")
      # Compact sorted-key JSON without randomness matches the booth's Smart Ballot Tracker
      vote_hash = cryptoutils.hash_b64(_canonical_ec_ballot_json(ld_vote))
    else:
      encrypted_vote = electionalgs.EncryptedVote.fromJSONDict(utils.from_json(raw_vote))
      vote_hash = encrypted_vote.get_hash()
    audited_ballot = AuditedBallot(raw_vote = raw_vote, vote_hash = vote_hash, election = election)
    audited_ballot.save()
    
    return SUCCESS
    

# we don't require frozen election to allow for ballot preview
@election_view()
def one_election_cast(request, election):
  """
  on a GET, this is a cancellation, on a POST it's a cast
  """
  if request.method == "GET":
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args = [election.uuid]))
    
  user = get_user(request)
  encrypted_vote = request.POST['encrypted_vote']

  save_in_session_across_logouts(request, 'encrypted_vote', encrypted_vote)

  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(one_election_cast_confirm, args=[election.uuid]))

def _voter_login_options(request, election, return_url):
  """
  The ways a voter can log in to this election: the password form, the login
  box for the election's other auth systems, or both.
  """
  # no voters yet: offer every enabled auth system
  auth_systems = election.voter_auth_systems() or None

  show_password = auth_systems is None or 'password' in auth_systems

  return {
    'show_password': show_password,
    'password_only': auth_systems == ['password'],
    'password_login_form': forms.VoterPasswordForm() if show_password else None,
    'login_box': auth_views.login_box_raw(request, return_url=return_url, auth_systems=auth_systems,
                                          use_default_auth_system=False),
  }

@election_view(allow_logins=True)
def password_voter_login(request, election):
  """
  This is used to log in as a voter for a particular election
  """
  
  # the URL to send the user to after they've logged in
  params = request.POST if request.method == "POST" else request.GET
  return_url = same_site_path(params.get('return_url'), reverse(one_election_cast_confirm, args=[election.uuid]))

  bad_voter_login = (request.GET.get('bad_voter_login', "0") == "1")

  # HEAD (sent by link checkers on the emailed login link) is answered like GET
  if request.method in ("GET", "HEAD"):
    # if user logged in somehow in the interim, e.g. using the login link for administration,
    # then go!
    if user_can_see_election(request, election):
      return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args = [election.uuid]))

    return render_template(request, 'password_voter_login',
                           {'election': election,
                            'return_url' : return_url,
                            'bad_voter_login' : bad_voter_login,
                            **_voter_login_options(request, election, return_url)})
  
  check_csrf(request)

  login_url = same_site_path(request.GET.get('login_url'), None)

  if not login_url:
    # login depending on whether this is a private election
    # cause if it's private the login is happening on the front page
    if election.private_p:
      login_url = reverse(url_names.election.ELECTION_PASSWORD_VOTER_LOGIN, args=[election.uuid])
    else:
      login_url = reverse(one_election_cast_confirm, args=[election.uuid])

  password_login_form = forms.VoterPasswordForm(request.POST)

  if password_login_form.is_valid():
    try:
      voter = election.voter_set.get(voter_login_id = password_login_form.cleaned_data['voter_id'].strip(),
                                     voter_password = password_login_form.cleaned_data['password'].strip())

      request.session['CURRENT_VOTER_ID'] = voter.id

      # if we're asked to cast, let's do it
      if request.POST.get('cast_ballot') == "1":
        return one_election_cast_confirm(request, election.uuid)
      
    except Voter.DoesNotExist:
      redirect_url = login_url + "?" + urlencode({
          'bad_voter_login' : '1',
          'return_url' : return_url
          })

      return HttpResponseRedirect(settings.SECURE_URL_HOST + redirect_url)
  else:
    # bad form, bad voter login
    redirect_url = login_url + "?" + urlencode({
        'bad_voter_login' : '1',
        'return_url' : return_url
        })

    return HttpResponseRedirect(settings.SECURE_URL_HOST + redirect_url)

  return HttpResponseRedirect(settings.SECURE_URL_HOST + return_url)

@election_view()
def password_voter_resend(request, election):
  """
  Resend the password to a voter who has forgotten it.
  This page opens in a new window so the voter doesn't lose their ballot.
  """
  # Only allow this for elections that use password voters and allow emails
  if not VOTERS_EMAIL:
    return render_template(request, 'password_voter_resend', {
      'election': election,
      'error': 'Email sending is not enabled on this server.'
    })

  can_send, reason = election.can_send_voter_emails()
  if not can_send:
    return render_template(request, 'password_voter_resend', {
      'election': election,
      'error': reason
    })

  if request.method == "GET":
    resend_form = forms.VoterPasswordResendForm()
    return render_template(request, 'password_voter_resend', {
      'election': election,
      'resend_form': resend_form
    })

  # POST - process the form
  check_csrf(request)
  resend_form = forms.VoterPasswordResendForm(request.POST)

  if not resend_form.is_valid():
    return render_template(request, 'password_voter_resend', {
      'election': election,
      'resend_form': resend_form,
      'error': 'Please enter a valid voter ID.'
    })

  voter_id = resend_form.cleaned_data['voter_id'].strip()

  # Look up the voter by voter_login_id
  voter = Voter.get_by_election_and_voter_id(election, voter_id)

  # Always show success message to prevent enumeration attacks
  # but only actually send if voter exists and is a password voter
  if voter and voter.voter_type == 'password' and voter.voter_email:
    # Queue the email
    election_vote_url = get_election_govote_url(election)
    tasks.single_voter_email.enqueue(
      voter_uuid=voter.uuid,
      subject_template='email/password_resend_subject.txt',
      body_template='email/password_resend_body.txt',
      extra_vars={'election_vote_url': election_vote_url},
    )

  return render_template(request, 'password_voter_resend', {
    'election': election,
    'sent': True
  })

@election_view()
def one_election_cast_confirm(request, election):
  user = get_user(request)    

  # if no encrypted vote, the user is reloading this page or otherwise getting here in a bad way
  if ('encrypted_vote' not in request.session) or request.session['encrypted_vote'] is None:
    return HttpResponseRedirect(settings.URL_HOST)

  # election not frozen or started
  if not election.voting_has_started():
    return render_template(request, 'election_not_started', {'election': election})

  voter = get_voter(request, user, election)
  
  # auto-register this person if the election is openreg
  if user and not voter and election.openreg:
    voter = _register_voter(election, user)
    
  # tallied election, no vote casting
  if election.encrypted_tally or election.result:
    return render_template(request, 'election_tallied', {'election': election})
    
  encrypted_vote = request.session['encrypted_vote']
  vote_fingerprint = cryptoutils.hash_b64(encrypted_vote)

  # if this user is a voter, prepare some stuff
  if voter:
    # a ballot that isn't valid JSON or doesn't decode cleanly under this election's scheme
    # can never be cast: drop it so the voter can vote again, instead of a 500
    vote_datatype = election.datatype.replace('Election', 'EncryptedVote')
    try:
      vote_json = utils.from_json(encrypted_vote)
      if election.is_ec:
        _validate_ec_ballot_shape(vote_json, election)
      ld_vote = datatypes.LDObject.fromDict(vote_json, type_hint=vote_datatype)
      if ld_vote is None:
        raise ValueError("empty encrypted vote")
      # EC ballots must arrive in canonical compact sorted-key JSON so the raw-byte
      # vote_fingerprint hashed above matches the tracker recomputed by verifiers.
      if election.is_ec and encrypted_vote != _canonical_ec_ballot_json(ld_vote):
        raise ValueError("non-canonical EC ballot encoding")
      vote = ld_vote.wrapped_obj
    except Exception:
      logging.warning("discarding unparseable or non-canonical encrypted vote for election %s" % election.uuid)
      del request.session['encrypted_vote']
      return HttpResponseBadRequest("Your ballot could not be read, so it was not cast. Please return to the election and vote again.")

    if 'HTTP_X_FORWARDED_FOR' in request.META:
      # HTTP_X_FORWARDED_FOR sometimes have a comma delimited list of IP addresses
      # Here we want the originating IP address
      # See http://docs.aws.amazon.com/ElasticLoadBalancing/latest/DeveloperGuide/x-forwarded-headers.html
      # and https://en.wikipedia.org/wiki/X-Forwarded-For
      cast_ip = request.META.get('HTTP_X_FORWARDED_FOR').split(',')[0].strip() or None
    else:
      cast_ip = request.META.get('REMOTE_ADDR', None)

    # prepare the vote to cast
    cast_vote_params = {
      'vote' : vote,
      'voter' : voter,
      'vote_hash': vote_fingerprint,
      'cast_at': datetime.datetime.utcnow(),
      'cast_ip': cast_ip
    }

    cast_vote = CastVote(**cast_vote_params)
  else:
    cast_vote = None
    
  if request.method == "GET":
    if voter:
      past_votes = CastVote.get_by_voter(voter)
      if len(past_votes) == 0:
        past_votes = None
    else:
      past_votes = None

    if cast_vote:
      # check for issues
      issues = cast_vote.issues(election)
    else:
      issues = None

    bad_voter_login = (request.GET.get('bad_voter_login', "0") == "1")

    # status update this vote
    if voter and voter.can_update_status():
      status_update_label = voter.user.update_status_template() % "your ballot tracker"
      status_update_message = "I voted in %s - my ballot tracker is %s.. #heliosvoting" % (get_election_url(election),cast_vote.vote_hash[:10])
    else:
      status_update_label = None
      status_update_message = None

    return_url = reverse(one_election_cast_confirm, args=[election.uuid])

    return render_template(request, 'election_cast_confirm', {
        'election' : election, 'vote_fingerprint': vote_fingerprint,
        'past_votes': past_votes, 'issues': issues, 'voter' : voter,
        'return_url': return_url,
        'status_update_label': status_update_label, 'status_update_message': status_update_message,
        'bad_voter_login': bad_voter_login,
        **_voter_login_options(request, election, return_url)})
      
  if request.method == "POST":
    check_csrf(request)
    
    # voting has not started or has ended
    if (not election.voting_has_started()) or election.voting_has_stopped():
      return HttpResponseRedirect(settings.URL_HOST)
            
    # if user is not logged in
    # bring back to the confirmation page to let him know
    if not voter:
      return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(one_election_cast_confirm, args=[election.uuid]))
    
    # status update?
    if request.POST.get('status_update', False):
      status_update_message = request.POST.get('status_update_message')
    else:
      status_update_message = None

    # don't store the vote in the voter's data structure until verification.
    # Tasks are queued in the database, so the vote and its verification task
    # are committed together and the worker sees neither before the commit.
    with transaction.atomic():
      cast_vote.save()
      tasks.cast_vote_verify_and_store.enqueue(
        cast_vote_id = cast_vote.id,
        status_update_message = status_update_message)
    
    # remove the vote from the store
    del request.session['encrypted_vote']
    
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(one_election_cast_done, args=[election.uuid]))
  
@election_view()
def one_election_cast_done(request, election):
  """
  This view needs to be loaded because of the IFRAME, but then this causes 
  problems if someone clicks "reload". So we need a strategy.
  We store the ballot hash in the session
  """
  user = get_user(request)
  voter = get_voter(request, user, election)

  if voter:
    votes = CastVote.get_by_voter(voter)

    # a voter can land here without a cast vote in this election (an old tab, a
    # bookmark, the back button); don't show them a confirmation, send them back
    # to the election
    if not votes:
      return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))

    vote_hash = votes[0].vote_hash
    cv_url = get_castvote_url(votes[0])

    # only log out if the setting says so *and* we're dealing
    # with a site-wide voter. Definitely remove current_voter
    # checking that voter.user != None is needed because voter.user may now be None if voter is password only
    if voter.user == user and voter.user is not None:
      logout = settings.LOGOUT_ON_CONFIRMATION
    else:
      logout = False
      request.session.pop('CURRENT_VOTER_ID', None)

    save_in_session_across_logouts(request, 'last_vote_hash', vote_hash)
    save_in_session_across_logouts(request, 'last_vote_cv_url', cv_url)
  else:
    vote_hash = request.session.get('last_vote_hash', None)
    logout = False
  
  # remote logout is happening asynchronously in an iframe to be modular given the logout mechanism
  # include_user is set to False if logout is happening
  return render_template(request, 'cast_done', {'election': election,
                                                'vote_hash': vote_hash, 'logout': logout},
                         include_user=(not logout))

@election_view()
@return_json
def one_election_result(request, election):
  if not election.result_released_at:
    raise PermissionDenied
  return election.result

@election_view()
@return_json
def one_election_result_proof(request, election):
  if not election.result_released_at:
    raise PermissionDenied
  return election.result_proof
  
@election_view(frozen=True)
def one_election_bboard(request, election):
  """
  UI to show election bboard
  """
  after = request.GET.get('after', None)
  try:
    offset = int(request.GET.get('offset', 0))
  except (ValueError, TypeError):
    offset = 0

  # Allowed pagination limits
  ALLOWED_LIMITS = [50, 100, 250, 500]
  try:
    limit = int(request.GET.get('limit', 50))
  except (ValueError, TypeError):
    limit = 50
  if limit not in ALLOWED_LIMITS:
    limit = 50
  
  order_by = 'voter_id'
  
  # unless it's by alias, in which case we better go by UUID
  if election.use_voter_aliases:
    order_by = 'alias'

  # if there's a specific voter
  if 'q' in request.GET:
    # FIXME: figure out the voter by voter_id
    voters = []
  else:
    # load a bunch of voters
    voters = Voter.get_by_election(election, after=after, limit=limit+1, order_by=order_by)
    
  more_p = len(voters) > limit
  if more_p:
    voters = voters[0:limit]
    next_after = getattr(voters[limit-1], order_by)
  else:
    next_after = None
    
  return render_template(request, 'election_bboard', {'election': election, 'voters': voters, 'next_after': next_after,
                'offset': offset, 'limit': limit, 'offset_plus_one': offset+1, 'offset_plus_limit': offset+limit,
                'voter_id': request.GET.get('voter_id', ''), 'allowed_limits': ALLOWED_LIMITS})

@election_view(frozen=True)
def one_election_audited_ballots(request, election):
  """
  UI to show election audited ballots
  """
  
  if 'vote_hash' in request.GET:
    try:
      b = AuditedBallot.get(election, request.GET['vote_hash'])
    except AuditedBallot.DoesNotExist:
      raise Http404
    return HttpResponse(b.raw_vote, content_type="text/plain")
    
  after = request.GET.get('after', None)
  try:
    offset = int(request.GET.get('offset', 0))
  except (ValueError, TypeError):
    offset = 0
  try:
    limit = int(request.GET.get('limit', 50))
  except (ValueError, TypeError):
    limit = 50
  
  audited_ballots = AuditedBallot.get_by_election(election, after=after, limit=limit+1)
    
  more_p = len(audited_ballots) > limit
  if more_p:
    audited_ballots = audited_ballots[0:limit]
    next_after = audited_ballots[limit-1].vote_hash
  else:
    next_after = None
    
  return render_template(request, 'election_audited_ballots', {'election': election, 'audited_ballots': audited_ballots, 'next_after': next_after,
                'offset': offset, 'limit': limit, 'offset_plus_one': offset+1, 'offset_plus_limit': offset+limit})

@election_admin()
def voter_delete(request, election, voter_uuid):
  """
  Voter deletion uses the same restrictions as voter file uploads:
  blocked once tallying has started or election has been tallied,
  as modifying voters after vote counting begins would compromise election integrity.
  """
  check_csrf(request)

  can_delete, _ = election.can_modify_voters()
  if not can_delete or not election.voter_identities_public()[0] or not election.ballot_ciphertexts_public()[0]:
    raise PermissionDenied()

  voter = Voter.get_by_election_and_uuid(election, voter_uuid)
  if voter:
    
    if voter.vote_hash:
      # send email to voter
      election_url = get_election_url(election)
      subject = "Your vote has been removed - %s" % election.name
      body = """
Your vote has been removed by an election administrator.

Election: %s
Election URL: %s

If you believe this was done in error, please contact the election administrator.

--
Helios
""" % (election.name, election_url)
      voter.send_message(subject, body)

      # log it
      election.append_log("Voter %s/%s and their vote were removed after election was frozen" % (voter.voter_type,voter.voter_id))

    elif election.frozen_at:
      # log it
      election.append_log("Voter %s/%s removed after election was frozen" % (voter.voter_type,voter.voter_id))

    voter.delete()
          
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(voters_list_pretty, args=[election.uuid]))

@election_admin(frozen=False)
def voters_clear(request, election):
  """
  Clear all voters from the election.
  Only allowed when election is not frozen.
  Requires POST with confirmation.
  """
  check_csrf(request)

  num_voters = election.num_voters

  if num_voters > 0:
    # Delete all voters for this election
    Voter.objects.filter(election=election).delete()

    # Log the action
    election.append_log("All voters cleared (%d voters removed)" % num_voters)

  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(voters_list_pretty, args=[election.uuid]))

@election_admin(frozen=False)
def one_election_set_reg(request, election):
  """
  Set whether this is open registration or not
  """
  check_csrf(request)

  # only allow this for public elections
  if not election.private_p:
    open_p = bool(int(request.POST['open_p']))
    election.openreg = open_p
    election.save()
  
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(voters_list_pretty, args=[election.uuid]))

@election_admin()
def one_election_set_featured(request, election):
  """
  Set whether this is a featured election or not
  """
  check_csrf(request)

  user = get_user(request)
  if not user_can_feature_election(user, election):
    raise PermissionDenied()

  featured_p = bool(int(request.POST['featured_p']))
  election.featured_p = featured_p
  election.save()
  
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))

@election_admin()
def one_election_archive(request, election):
  check_csrf(request)

  archive_p = request.POST.get('archive_p', True)

  if bool(int(archive_p)):
    election.archived_at = datetime.datetime.utcnow()
  else:
    election.archived_at = None

  election.save()

  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))

@election_admin()
@require_http_methods(["POST"])
def one_election_delete(request, election):
  """
  Soft delete an election. The election will be hidden from all users except site admins.
  Requires POST request with CSRF protection.
  """
  check_csrf(request)

  election.soft_delete()

  # After deletion, redirect to admin's election list since the election is now invisible
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.ELECTIONS_ADMINISTERED))

@election_admin()
def one_election_copy(request, election):
  check_csrf(request)

  # new short name by uuid, because it's easier and the user can change it.
  new_uuid = str(uuid.uuid4())
  new_short_name = new_uuid
  
  new_election = Election.objects.create(
    admin = election.admin,
    uuid = new_uuid,
    datatype = settings.HELIOS_DEFAULT_ELECTION_DATATYPE,
    short_name = new_short_name,
    name = "Copy of " + election.name,
    election_type = election.election_type,
    private_p = election.private_p,
    help_email = election.help_email,
    description = election.description_bleached,
    questions = election.questions,
    eligibility = election.eligibility,
    openreg = election.openreg,
    use_voter_aliases = election.use_voter_aliases,
    use_advanced_audit_features = election.use_advanced_audit_features,
    randomize_answer_order = election.randomize_answer_order,
    registration_starts_at = election.registration_starts_at,
    voting_starts_at = election.voting_starts_at,
    voting_ends_at = election.voting_ends_at,
    cast_url = settings.SECURE_URL_HOST + reverse(one_election_cast, args=[new_uuid])
  )
  

  new_election.generate_trustee(new_election.get_cryptosystem(ELGAMAL_PARAMS))
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[new_election.uuid]))

# changed from admin to view because 
# anyone can see the questions, the administration aspect is now
# built into the page
@election_view()
def one_election_questions(request, election):
  questions_json = utils.to_json(election.questions)
  user = get_user(request)
  admin_p = user_can_admin_election(user, election)

  return render_template(request, 'election_questions', {'election': election, 'questions_json' : questions_json, 'admin_p': admin_p})

def _check_eligibility(election, user):
  # prevent password-users from signing up willy-nilly for other elections, doesn't make sense
  if user.user_type == 'password':
    return False

  return election.user_eligible_p(user)

def _register_voter(election, user):
  if not _check_eligibility(election, user):
    return None
    
  return Voter.register_user_in_election(user, election)
    
@election_view()
def one_election_register(request, election):
  if not election.openreg:
    return HttpResponseForbidden('registration is closed for this election')
    
  check_csrf(request)
    
  user = get_user(request)
  voter = Voter.get_by_election_and_user(election, user)
  
  if not voter:
    voter = _register_voter(election, user)
    
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))

@election_admin(frozen=False)
def one_election_save_questions(request, election):
  check_csrf(request)
  
  questions = utils.from_json(request.POST['questions_json'])
  questions_saved = election.save_questions_safely(questions)
  
  if questions_saved:
    election.save()
    return SUCCESS
  else:
    return FAILURE

@transaction.atomic
@election_admin(frozen=False)
def one_election_freeze(request, election):
  # figure out the number of questions and trustees
  issues = election.issues_before_freeze

  if request.method == "GET":
    return render_template(request, 'election_freeze', {'election': election, 'issues' : issues, 'issues_p' : len(issues) > 0})
  else:
    check_csrf(request)
    
    election.freeze()

    if get_user(request):
      return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))
    else:
      return SUCCESS    

def _check_election_tally_type(election):
  for q in election.questions:
    if q['tally_type'] != "homomorphic":
      return False
  return True

@election_admin(frozen=True)
def one_election_compute_tally(request, election):
  """
  tallying is done all at a time now
  """
  if not _check_election_tally_type(election):
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW,args=[election.election_id]))

  if (
      election.result_released_at
      or not election.ballot_ciphertexts_public()[0]
      or not election.voter_identities_public()[0]
  ):
    return HttpResponseForbidden("Tallying can no longer be started for this closed election.")

  num_pending_votes = election.num_pending_votes

  if request.method == "GET":
    return render_template(request, 'election_compute_tally', {
      'election': election,
      'num_pending_votes': num_pending_votes
    })

  check_csrf(request)

  # Prevent tabulation if there are votes still waiting to be verified
  if num_pending_votes > 0:
    return render_template(request, 'election_compute_tally', {
      'election': election,
      'num_pending_votes': num_pending_votes
    })

  now = datetime.datetime.utcnow()
  if not election.voting_ended_at:
    election.voting_ended_at = now

  if not election.tallying_started_at:
    election.tallying_started_at = now
  with transaction.atomic():
    election.save()
    tasks.election_compute_tally.enqueue(election_id = election.id)

  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW,args=[election.uuid]))

@trustee_check
def trustee_decrypt_and_prove(request, election, trustee):
  if not _check_election_tally_type(election) or election.encrypted_tally is None:
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW,args=[election.uuid]))
    
  return render_template(request, 'trustee_decrypt_and_prove', {
    'election': election,
    'trustee': trustee,
    'election_hash': election.compute_hash(),
  })
  
@trustee_check
def trustee_upload_decryption(request, election, trustee):
  check_csrf(request)

  if not election.frozen_at or not _check_election_tally_type(election) or election.encrypted_tally is None:
    return FAILURE

  # the upload is user-supplied JSON (the result textarea is editable), so a
  # missing or malformed payload is a failed verification, not a server error
  try:
    factors_and_proofs = utils.from_json(request.POST.get('factors_and_proofs', ''))
  except Exception:
    # from_json raises a bare Exception for unparseable input
    factors_and_proofs = None

  try:
    if election.is_ec:
      prefix = election.datatype.rsplit('/', 1)[0]
      factor_type = '%s/ECPoint' % prefix
      proof_type = '%s/EGZKProof' % prefix
    else:
      factor_type = 'core/BigInteger'
      proof_type = 'legacy/EGZKProof'

    # verify the decryption factors
    trustee.decryption_factors = [[datatypes.LDObject.fromDict(factor, type_hint=factor_type).wrapped_obj for factor in one_q_factors] for one_q_factors in factors_and_proofs['decryption_factors']]

    # each proof needs to be deserialized
    trustee.decryption_proofs = [[datatypes.LDObject.fromDict(proof, type_hint=proof_type).wrapped_obj for proof in one_q_proofs] for one_q_proofs in factors_and_proofs['decryption_proofs']]

    verified = trustee.verify_decryption_proofs()
  except (KeyError, TypeError, ValueError, IndexError, AttributeError) as e:
    logging.warning("malformed decryption upload for trustee %s: %s: %s" % (trustee.uuid, type(e).__name__, e))
    return FAILURE

  if verified:
    trustee.save()
    
    try:
      # send a note to admin
      election.admin.send_message("%s - trustee partial decryption" % election.name, "trustee %s (%s) did their partial decryption." % (trustee.name, trustee.email))
    except:
      # ah well
      pass
    
    return SUCCESS
  else:
    return FAILURE

@election_admin(frozen=True)
def release_result(request, election):
  """
  result is computed and now it's time to release the result
  """
  election_url = get_election_url(election)

  if request.method == "POST":
    check_csrf(request)

    if election.result_released_at:
      return HttpResponseForbidden("Results have already been released for this election.")

    election.release_result()
    election.save()

    if request.POST.get('send_email', ''):
      return HttpResponseRedirect("%s?%s" % (settings.SECURE_URL_HOST + reverse(voters_email, args=[election.uuid]),urlencode({'template': 'result'})))
    else:
      return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))

  # if just viewing the form or the form is not valid
  return render_template(request, 'release_result', {'election': election})

@election_admin(frozen=True)
def combine_decryptions(request, election):
  """
  combine trustee decryptions
  """

  election_url = get_election_url(election)

  if request.method == "POST":
    check_csrf(request)

    try:
      election.combine_decryptions()
    except TallyDecryptionError:
      logging.error("decryption factors do not decrypt the tally for election %s" % election.uuid)
      return render_template(request, 'combine_decryptions', {'election': election, 'decryption_failed': True})
    election.save()

    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))

  # if just viewing the form or the form is not valid
  return render_template(request, 'combine_decryptions', {'election': election})

@election_admin(frozen=True)
def one_election_set_result_and_proof(request, election):
  if election.tally_type != "homomorphic" or election.encrypted_tally == None:
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.election_id]))

  check_csrf(request)

  election.result = utils.from_json(request.POST['result'])
  election.result_proof = utils.from_json(request.POST['result_proof'])
  election.save()

  if get_user(request):
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))
  else:
    return SUCCESS
  
  
@election_view()
def voters_list_pretty(request, election):
  """
  Show the list of voters
  now using Django pagination
  """

  # for django pagination support
  try:
    page = int(request.GET.get('page', 1))
  except (ValueError, TypeError):
    page = 1
  try:
    limit = int(request.GET.get('limit', 50))
  except (ValueError, TypeError):
    limit = 50
  # a zero or negative limit would crash the paginator
  if limit < 1:
    limit = 50
  q = request.GET.get('q','')
  
  identities_public, _ = election.voter_identities_public()

  if election.use_voter_aliases:
    order_by = 'alias'
  elif not identities_public:
    order_by = 'uuid'
  else:
    order_by = 'user__user_id'

  user = get_user(request)
  admin_p = user_can_admin_election(user, election)

  categories = None
  eligibility_category_id = None

  try:
    if admin_p and can_list_categories(user.user_type):
      categories = AUTH_SYSTEMS[user.user_type].list_categories(user)
      eligibility_category_id = election.eligibility_category_id(user.user_type)
  except AuthenticationExpired:
    return user_reauth(request, user)
  
  # files being processed
  voter_files = election.voterfile_set.all().order_by('-uploaded_at')

  # load a bunch of voters
  # voters = Voter.get_by_election(election, order_by=order_by)
  voters = Voter.objects.filter(election = election).order_by(order_by).defer('vote')

  if q != '':
    from django.db.models import Q
    
    if not identities_public:
      # Never search by name, email, or login ID once identities are withheld (all users, including admins)
      query = Q(vote_hash__icontains=q)
      if election.use_voter_aliases:
        query |= Q(alias__icontains=q)
      voters = voters.filter(query)
    elif admin_p:
      # Admins can search all fields
      query = Q(voter_name__icontains=q) | Q(voter_email__icontains=q) | Q(voter_login_id__icontains=q)
      if election.use_voter_aliases:
        query |= Q(alias__icontains=q)
      voters = voters.filter(query)
    elif election.use_voter_aliases:
      voters = voters.filter(alias__icontains = q)
    else:
      voters = voters.filter(voter_name__icontains = q)

  voter_paginator = Paginator(voters, limit)
  # get_page falls back to the last page for a page past the end (old links,
  # or a search that narrows the list), and to page 1 for an invalid one
  voters_page = voter_paginator.get_page(page)

  total_voters = voter_paginator.count

  # Check if voter emails can be sent
  can_send_emails, email_disabled_reason = election.can_send_voter_emails()

  # Check if voter modifications (uploads, deletions) are allowed
  can_modify_voters, modify_voters_disabled_reason = election.can_modify_voters()
  ciphertexts_public, ciphertexts_reason = election.ballot_ciphertexts_public()
  if can_modify_voters and (not identities_public or not ciphertexts_public):
    can_modify_voters = False
    modify_voters_disabled_reason = "Election has closed"

  return render_template(request, 'voters_list',
                         {'election': election, 'voters_page': voters_page,
                          'voters': voters_page.object_list, 'admin_p': admin_p,
                          'voter_identities_public': identities_public,
                          'email_voters': VOTERS_EMAIL,
                          'can_send_emails': can_send_emails,
                          'email_disabled_reason': email_disabled_reason,
                          'limit': limit, 'total_voters': total_voters,
                          'upload_p': VOTERS_UPLOAD,
                          'can_modify_voters': can_modify_voters,
                          'modify_voters_disabled_reason': modify_voters_disabled_reason,
                          'q' : q,
                          'voter_files': voter_files,
                          'categories': categories,
                          'eligibility_category_id' : eligibility_category_id})

@election_view()
def voters_download_csv(request, election):
  """
  Download the list of voters as CSV, showing only the fields visible to the current user
  """
  import csv
  from django.http import HttpResponse
  
  user = get_user(request)
  admin_p = user_can_admin_election(user, election)
  identities_public, _ = election.voter_identities_public()
  
  # Get all voters (no pagination for CSV export)
  if election.use_voter_aliases:
    order_by = 'alias'
  elif not identities_public:
    order_by = 'uuid'
  else:
    order_by = 'user__user_id'
  voters = Voter.objects.filter(election=election).order_by(order_by).defer('vote')
  
  # Apply search filter if provided
  q = request.GET.get('q', '')
  if q:
    from django.db.models import Q
    
    if not identities_public:
      query = Q(vote_hash__icontains=q)
      if election.use_voter_aliases:
        query |= Q(alias__icontains=q)
      voters = voters.filter(query)
    elif admin_p:
      # Admins can search all fields
      query = Q(voter_name__icontains=q) | Q(voter_email__icontains=q) | Q(voter_login_id__icontains=q)
      if election.use_voter_aliases:
        query |= Q(alias__icontains=q)
      voters = voters.filter(query)
    elif election.use_voter_aliases:
      voters = voters.filter(alias__icontains=q)
    else:
      voters = voters.filter(voter_name__icontains=q)
  
  # Create the HttpResponse object with CSV header
  response = HttpResponse(content_type='text/csv')
  response['Content-Disposition'] = f'attachment; filename="voters_{election.short_name}_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}.csv"'
  
  writer = csv.writer(response)
  
  # Write headers based on what's visible to the user
  headers = []
  if identities_public:
    if admin_p:
      headers.extend(['Login', 'Email Address'])
    if admin_p or not election.use_voter_aliases:
      headers.append('Name')
      headers.append('Voter Type')
  elif not election.use_voter_aliases:
    headers.append('Voter UUID')
  
  if election.use_voter_aliases:
    headers.append('Alias')
  
  headers.append('Smart Ballot Tracker')
  if identities_public:
    headers.append('Vote Cast At')
  
  writer.writerow(headers)
  
  # Write voter data
  for voter in voters:
    row = []
    
    if identities_public:
      if admin_p:
        row.append(voter.voter_login_id)
        row.append(voter.voter_email)
      if admin_p or not election.use_voter_aliases:
        row.append(voter.name)
        row.append(voter.voter_type)
    elif not election.use_voter_aliases:
      row.append(voter.uuid)
    
    if election.use_voter_aliases:
      row.append(voter.alias)
    
    row.append(voter.vote_hash if voter.vote_hash else '')
    if identities_public:
      row.append(voter.cast_at.strftime('%Y-%m-%d %H:%M:%S') if voter.cast_at else '')
    
    writer.writerow(row)
  
  return response

@election_admin()
def election_log_download_csv(request, election):
  """
  Download the election log as CSV (admin only)
  """
  import csv
  from django.http import HttpResponse
  from .models import ElectionLog

  # Get all log entries ordered by timestamp (oldest first for chronological reading)
  logs = ElectionLog.objects.filter(election=election).order_by('at')

  # Create the HttpResponse object with CSV header
  response = HttpResponse(content_type='text/csv')
  response['Content-Disposition'] = f'attachment; filename="election_log_{election.short_name}_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}.csv"'

  writer = csv.writer(response)

  # Write header row
  writer.writerow(['Timestamp', 'Event'])

  identities_public, _ = election.voter_identities_public()

  # Write log entries
  for log in logs:
    event_text = log.log
    if not identities_public and event_text.startswith('Voter '):
      event_text = re.sub(
          r'^Voter .+?( (?:and their vote were )?removed after election was frozen)$',
          r'Voter [redacted]\1',
          event_text,
      )
    writer.writerow([
      log.at.strftime('%Y-%m-%d %H:%M:%S') if log.at else '',
      event_text
    ])

  return response

@election_admin(frozen=False)
def voters_eligibility(request, election):
  """
  set eligibility for voters
  """
  user = get_user(request)

  if request.method == "GET":
    # this shouldn't happen, only POSTs
    return HttpResponseRedirect("/")

  check_csrf(request)

  # for now, private elections cannot change eligibility
  if election.private_p:
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(voters_list_pretty, args=[election.uuid]))

  # eligibility
  eligibility = request.POST['eligibility']

  if eligibility in ['openreg', 'limitedreg']:
    election.openreg= True

  if eligibility == 'closedreg':
    election.openreg= False

  if eligibility == 'limitedreg':
    # now process the constraint
    category_id = request.POST['category_id']

    constraint = AUTH_SYSTEMS[user.user_type].generate_constraint(category_id, user)
    election.eligibility = [{'auth_system': user.user_type, 'constraint': [constraint]}]
  else:
    election.eligibility = None

  election.save()
  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(voters_list_pretty, args=[election.uuid]))
  
@election_admin()
def voters_upload(request, election):
  """
  Upload a CSV of voters with
  voter_type, voter_id, optional_additional_params (e.g. email, name)
  """

  # don't allow voter upload when election is tallied or closed past privacy cutoff
  can_upload, reason = election.can_modify_voters()
  if not can_upload or not election.voter_identities_public()[0] or not election.ballot_ciphertexts_public()[0]:
    raise PermissionDenied()

  if request.method == "GET":
    return render_template(request, 'voters_upload', {'election': election, 'error': request.GET.get('e',None)})
    
  if request.method == "POST":
    check_csrf(request)

    if bool(request.POST.get('confirm_p', 0)):
      # a double click or a resubmitted confirmation finds no pending file;
      # the first one already queued it, so just show the voter list
      voter_file_id = request.session.pop('voter_file_id', None)
      if voter_file_id:
        # launch the background task to parse that file
        tasks.voter_file_process.enqueue(voter_file_id = voter_file_id)

      return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(voters_list_pretty, args=[election.uuid]))
    else:
      # we need to confirm
      if 'voters_file' in request.FILES:
        voters_file = request.FILES['voters_file']
        voter_file_obj = election.add_voters_file(voters_file)

        request.session['voter_file_id'] = voter_file_obj.id

        problems = []

        # import the first few lines to check
        try:
          voters = [v for v in voter_file_obj.itervoters()][:5]
          if len(voters) == 0:
            raise Exception("no valid lines found in voter file")
        except Exception as e:
          voters = []
          problems.append("your CSV file could not be processed because %s" % str(e))

        return render_template(request, 'voters_upload_confirm', {'election': election, 'voters': voters, 'problems': problems})
      else:
        return HttpResponseRedirect("%s?%s" % (settings.SECURE_URL_HOST + reverse(voters_upload, args=[election.uuid]), urlencode({'e':'no voter file specified, try again'})))

@election_admin()
def voters_upload_cancel(request, election):
  """
  cancel upload of CSV file
  """
  check_csrf(request)

  voter_file_id = request.session.get('voter_file_id', None)
  if voter_file_id:
    vf = VoterFile.objects.get(id = voter_file_id)
    vf.delete()
    del request.session['voter_file_id']

  return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))

@election_admin(frozen=True)
def voters_email(request, election):
  if not VOTERS_EMAIL:
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))

  # Check if voter emails can be sent for this election
  can_send, reason = election.can_send_voter_emails()
  if not can_send:
    return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))

  TEMPLATES = [
    ('vote', 'Time to Vote'),
    ('simple', 'Simple'),
    ('info', 'Additional Info'),
    ('result', 'Election Result')
    ]

  template = request.GET.get('template', 'vote')
  if not template in [t[0] for t in TEMPLATES]:
    raise Exception("bad template")

  identities_public, identities_reason = election.voter_identities_public()
  voter_id = request.GET.get('voter_id', None) or request.POST.get('voter_id', None)

  if voter_id:
    if not identities_public:
      return HttpResponseForbidden(identities_reason)
    voter = Voter.get_by_election_and_voter_id(election, voter_id)
    if not voter:
      raise Exception("Voter not found")
  else:
    voter = None
  
  election_url = get_election_url(election)
  election_vote_url = get_election_govote_url(election)

  # the preview shows how a voter logs in; the election may have no voters yet
  sample_voter = voter or (election.voter_set.first() if identities_public else None)

  default_subject = render_text_template('email/%s_subject.txt' % template, {
      'custom_subject': "<SUBJECT>"
})
  default_body = render_text_template('email/%s_body.txt' % template, {
      'election' : election,
      'election_url' : election_url,
      'election_vote_url' : election_vote_url,
      'custom_subject' : default_subject,
      'custom_message': '<BODY>',
      'voter': {'vote_hash' : '<SMART_TRACKER>',
                'name': '<VOTER_NAME>',
                'voter_login_id': '<VOTER_LOGIN_ID>',
                'voter_password': '<VOTER_PASSWORD>',
                'voter_type' : sample_voter.voter_type if sample_voter else None,
                'election' : election}
      })

  if request.method == "GET":
    email_form = forms.EmailVotersForm(initial={'subject': election.name, 'body': ' '})
    if voter:
      email_form.fields['send_to'].widget = email_form.fields['send_to'].hidden_widget()
  else:
    check_csrf(request)

    email_form = forms.EmailVotersForm(request.POST)
    
    if email_form.is_valid():
      
      # the client knows to submit only once with a specific voter_id
      subject_template = 'email/%s_subject.txt' % template
      body_template = 'email/%s_body.txt' % template

      extra_vars = {
        'custom_subject' : email_form.cleaned_data['subject'],
        'custom_message' : email_form.cleaned_data['body'],
        'election_vote_url' : election_vote_url,
        'election_url' : election_url
        }
        
      voter_constraints_include = None
      voter_constraints_exclude = None

      if voter:
        tasks.single_voter_email.enqueue(voter_uuid = voter.uuid, subject_template = subject_template, body_template = body_template, extra_vars = extra_vars)
      else:
        # exclude those who have not voted
        if email_form.cleaned_data['send_to'] == 'voted':
          voter_constraints_exclude = {'vote_hash' : None}
          
        # include only those who have not voted
        if email_form.cleaned_data['send_to'] == 'not-voted':
          voter_constraints_include = {'vote_hash': None}

        tasks.voters_email.enqueue(election_id = election.id, subject_template = subject_template, body_template = body_template, extra_vars = extra_vars, voter_constraints_include = voter_constraints_include, voter_constraints_exclude = voter_constraints_exclude)

      # this batch process is all async, so we can return a nice note
      return HttpResponseRedirect(settings.SECURE_URL_HOST + reverse(url_names.election.ELECTION_VIEW, args=[election.uuid]))
    
  return render_template(request, "voters_email", {
      'email_form': email_form, 'election': election,
      'voter': voter,
      'default_subject': default_subject,
      'default_body' : default_body,
      'template' : template,
      'templates' : TEMPLATES})    

# Individual Voters
@election_view()
@return_json
def voter_list(request, election):
  # normalize limit
  limit = int(request.GET.get('limit', 500))
  if limit > 500: limit = 500
    
  voters = list(Voter.get_by_election(election, order_by='uuid', after=request.GET.get('after',None), limit= limit))
  for v in voters:
    v.election = election
  return [v.ld_object.toDict() for v in voters]
  
@election_view()
@return_json
def one_voter(request, election, voter_uuid):
  """
  View a single voter's info as JSON.
  """
  voter = Voter.get_by_election_and_uuid(election, voter_uuid)
  if not voter:
    raise Http404
  voter.election = election
  return voter.toJSONDict()  

@election_view()
@return_json
def voter_votes(request, election, voter_uuid):
  """
  all cast votes by a voter
  """
  allowed, reason = election.ballot_ciphertexts_public()
  if not allowed:
    return HttpResponseForbidden(reason)
  voter = Voter.get_by_election_and_uuid(election, voter_uuid)
  if voter:
    voter.election = election
  votes = CastVote.get_by_voter(voter)
  for cv in votes:
    cv.voter = voter
  return [v.toJSONDict()  for v in votes]

@election_view()
@return_json
def voter_last_vote(request, election, voter_uuid):
  """
  all cast votes by a voter
  """
  allowed, reason = election.ballot_ciphertexts_public()
  if not allowed:
    return HttpResponseForbidden(reason)
  voter = Voter.get_by_election_and_uuid(election, voter_uuid)
  if voter:
    voter.election = election
  return voter.last_cast_vote().toJSONDict()

##
## cast ballots
##

@election_view()
@return_json
def ballot_list(request, election):
  """
  this will order the ballots from most recent to oldest.
  and optionally take a after parameter.
  """
  limit = after = None
  if 'limit' in request.GET:
    try:
      limit = int(request.GET['limit'])
    except (ValueError, TypeError):
      limit = -1
    if limit < 0:
      return HttpResponseBadRequest("limit must be a non-negative number")
  if 'after' in request.GET:
    # cast_at is published with str(datetime), which includes microseconds
    # whenever they're non-zero, so accept both forms as pagination input
    after = None
    for fmt in ('%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%d %H:%M:%S'):
      try:
        after = datetime.datetime.strptime(request.GET['after'], fmt)
        break
      except ValueError:
        pass
    if after is None:
      return HttpResponseBadRequest("after must be a timestamp like 2017-10-17 05:08:27.938681")

  voters = list(Voter.get_by_election(election, cast=True, order_by='cast_at', limit=limit, after=after))
  for v in voters:
    v.election = election

  # we explicitly cast this to a short cast vote
  return [v.last_cast_vote().ld_object.short.toDict(complete=True) for v in voters]


##
## Email opt-out/opt-in views
##

from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.core.mail import send_mail
from django.conf import settings
from validate_email import validate_email
from .models import EmailOptOut


def get_client_ip(request):
    """Get client IP address from request"""
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0]
    else:
        ip = request.META.get('REMOTE_ADDR')
    return ip


@require_http_methods(["GET", "POST"])
def optout_form(request):
    """Show the opt-out form and process opt-out requests"""
    if request.method == "GET":
        return render_template(request, 'optout_form', {
            'action': 'optout',
            'title': 'Opt Out of Helios Emails',
            'description': 'Enter your email address to stop receiving all emails from Helios voting system.'
        })
    
    # POST: Process opt-out request
    email = request.POST.get('email', '').strip()
    
    if not email:
        return render_template(request, 'optout_form', {
            'action': 'optout',
            'title': 'Opt Out of Helios Emails',
            'description': 'Enter your email address to stop receiving all emails from Helios voting system.',
            'error': 'Email address is required'
        })
    
    if not validate_email(email):
        return render_template(request, 'optout_form', {
            'action': 'optout',
            'title': 'Opt Out of Helios Emails',
            'description': 'Enter your email address to stop receiving all emails from Helios voting system.',
            'error': 'Invalid email address'
        })
    
    # Generate confirmation code
    confirmation_code = utils.generate_email_confirmation_code(email, 'optout')
    
    # Send confirmation email
    subject = "Confirm your opt-out from Helios emails"
    confirmation_path = reverse('optout_confirm', kwargs={'email': email, 'code': confirmation_code})
    confirmation_url = request.build_absolute_uri(confirmation_path)
    
    body = f"""
Please confirm that you want to opt out of all Helios voting system emails.

Click this link to confirm: {confirmation_url}

If you did not request this, please ignore this email.

--
Helios Voting System
"""
    
    try:
        send_mail(
            subject,
            body,
            settings.DEFAULT_FROM_EMAIL,
            [email],
            fail_silently=False
        )
        return HttpResponseRedirect(reverse('optout_success'))
    except Exception as e:
        return render_template(request, 'optout_form', {
            'action': 'optout',
            'title': 'Opt Out of Helios Emails',
            'description': 'Enter your email address to stop receiving all emails from Helios voting system.',
            'error': f'Failed to send confirmation email: {str(e)}'
        })


@require_http_methods(["GET"])
def optout_success(request):
    """Show opt-out success page"""
    return render_template(request, 'optout_success', {
        'action': 'optout',
        'title': 'Opt-Out Confirmation Sent',
        'message': 'We have sent you a confirmation email. Please click the link in the email to complete your opt-out request.'
    })


@require_http_methods(["GET", "HEAD", "POST"])
def optout_confirm(request, email, code):
    """Confirm opt-out with HMAC verification"""
    if not utils.verify_email_confirmation_code(email, 'optout', code):
        raise Http404("Invalid confirmation link")

    # HEAD (sent by mail link scanners on the emailed link) is answered like GET
    if request.method in ("GET", "HEAD"):
        # Show confirmation form
        return render_template(request, 'optout_confirm_form', {
            'action': 'optout',
            'title': 'Confirm Opt-Out',
            'description': 'Please confirm that you want to opt out of all Helios voting system emails.',
            'email': email
        })

    # POST: Perform the opt-out action
    check_csrf(request)

    # Add to opt-out list
    user_agent = request.META.get('HTTP_USER_AGENT', '')
    ip_address = get_client_ip(request)

    EmailOptOut.add_opt_out(email, user_agent, ip_address)

    return render_template(request, 'optout_confirmed', {
        'action': 'optout',
        'title': 'Successfully Opted Out',
        'message': f'The email address {email} has been successfully opted out of all Helios emails.',
        'email': email
    })


@require_http_methods(["GET", "POST"])
def optin_form(request):
    """Show the opt-in form and process opt-in requests"""
    if request.method == "GET":
        return render_template(request, 'optout_form', {
            'action': 'optin',
            'title': 'Opt Back Into Helios Emails',
            'description': 'Enter your email address to resume receiving emails from Helios voting system.'
        })
    
    # POST: Process opt-in request
    email = request.POST.get('email', '').strip()
    
    if not email:
        return render_template(request, 'optout_form', {
            'action': 'optin',
            'title': 'Opt Back Into Helios Emails',
            'description': 'Enter your email address to resume receiving emails from Helios voting system.',
            'error': 'Email address is required'
        })
    
    if not validate_email(email):
        return render_template(request, 'optout_form', {
            'action': 'optin',
            'title': 'Opt Back Into Helios Emails',
            'description': 'Enter your email address to resume receiving emails from Helios voting system.',
            'error': 'Invalid email address'
        })
    
    # Check if email is actually opted out
    if not EmailOptOut.is_opted_out(email):
        return render_template(request, 'optout_not_opted_out', {'email': email})
    
    # Generate confirmation code
    confirmation_code = utils.generate_email_confirmation_code(email, 'optin')
    
    # Send confirmation email
    subject = "Confirm your opt-in to Helios emails"
    confirmation_path = reverse('optin_confirm', kwargs={'email': email, 'code': confirmation_code})
    confirmation_url = request.build_absolute_uri(confirmation_path)
    
    body = f"""
Please confirm that you want to opt back in to Helios voting system emails.

Click this link to confirm: {confirmation_url}

If you did not request this, please ignore this email.

--
Helios Voting System
"""
    
    try:
        send_mail(
            subject,
            body,
            settings.DEFAULT_FROM_EMAIL,
            [email],
            fail_silently=False
        )
        return HttpResponseRedirect(reverse('optin_success'))
    except Exception as e:
        return render_template(request, 'optout_form', {
            'action': 'optin',
            'title': 'Opt Back Into Helios Emails',
            'description': 'Enter your email address to resume receiving emails from Helios voting system.',
            'error': f'Failed to send confirmation email: {str(e)}'
        })


@require_http_methods(["GET"])
def optin_success(request):
    """Show opt-in success page"""
    return render_template(request, 'optout_success', {
        'action': 'optin',
        'title': 'Opt-In Confirmation Sent',
        'message': 'We have sent you a confirmation email. Please click the link in the email to complete your opt-in request.'
    })


@require_http_methods(["GET", "HEAD", "POST"])
def optin_confirm(request, email, code):
    """Confirm opt-in with HMAC verification"""
    if not utils.verify_email_confirmation_code(email, 'optin', code):
        raise Http404("Invalid confirmation link")

    # HEAD (sent by mail link scanners on the emailed link) is answered like GET
    if request.method in ("GET", "HEAD"):
        # Check if email is actually opted out before showing the form
        if not EmailOptOut.is_opted_out(email):
            return render_template(request, 'optout_not_opted_out', {'email': email})

        # Show confirmation form
        return render_template(request, 'optout_confirm_form', {
            'action': 'optin',
            'title': 'Confirm Opt-In',
            'description': 'Please confirm that you want to resume receiving emails from Helios voting system.',
            'email': email
        })

    # POST: Perform the opt-in action
    check_csrf(request)

    # Remove from opt-out list
    removed = EmailOptOut.remove_opt_out(email)

    if not removed:
        return render_template(request, 'optout_not_opted_out', {'email': email})

    return render_template(request, 'optout_confirmed', {
        'action': 'optin',
        'title': 'Successfully Opted Back In',
        'message': f'The email address {email} has been successfully opted back in to Helios emails.',
        'email': email
    })




