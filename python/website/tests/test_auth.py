# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Unit tests for the verification of the ALB identity headers. The tests generate their own EC P-256
(ALB) and RSA (Cognito) keys and mock the HTTP requests that fetch the public keys.

Run with: pytest python/website/tests

"""

import base64
import json
import logging
import time

import flask
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from flask import g

import research_pacs.website.auth as auth
import research_pacs.website.main as main
from research_pacs.shared.util import ClientList

REGION = 'us-east-1'
ALB_ARN = 'arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/rpacs-alb/50dc6c495c0c9188'
OTHER_ALB_ARN = 'arn:aws:elasticloadbalancing:us-east-1:210987654321:loadbalancer/app/evil-alb/0123456789abcdef'
USER_POOL_ID = 'us-east-1_AbCdEf123'
CLIENT_ID = '1example23456789abcdefghij'
ISSUER = f'https://cognito-idp.{REGION}.amazonaws.com/{USER_POOL_ID}'
ALB_KID = '12345678-1234-1234-1234-123456789012'
COGNITO_KID = 'cognito-kid-1'
SUB = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'


# ---------------------------------------------------------------------------------------------
# Keys and token helpers
# ---------------------------------------------------------------------------------------------

def _b64(data):
  """base64url encoding with the `=` padding that the ALB uses"""
  return base64.urlsafe_b64encode(data).decode()


def _b64_json(obj):
  return _b64(json.dumps(obj).encode())


ALB_KEY = ec.generate_private_key(ec.SECP256R1())
OTHER_EC_KEY = ec.generate_private_key(ec.SECP256R1())
COGNITO_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

ALB_PUBLIC_PEM = ALB_KEY.public_key().public_bytes(
  serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def make_alb_token(claims=None, header=None, key=ALB_KEY):
  """Build an ALB-style X-Amzn-Oidc-Data token: ES256, padded base64url segments"""
  now = int(time.time())
  jwt_header = {'typ': 'JWT', 'kid': ALB_KID, 'alg': 'ES256', 'iss': ISSUER, 'client': CLIENT_ID,
                'signer': ALB_ARN, 'exp': now + 120}
  jwt_header.update(header or {})
  payload = {'sub': SUB, 'email_verified': 'true', 'email': 'alice@example.com',
             'username': 'alice', 'exp': now + 120, 'iss': ISSUER}
  payload.update(claims or {})
  signing_input = f'{_b64_json(jwt_header)}.{_b64_json(payload)}'
  signature = jwt.algorithms.ECAlgorithm(jwt.algorithms.ECAlgorithm.SHA256).sign(
    signing_input.encode(), key)
  return f'{signing_input}.{_b64(signature)}'


def make_access_token(claims=None, key=COGNITO_KEY, kid=COGNITO_KID, algorithm='RS256'):
  """Build a Cognito-style access token"""
  now = int(time.time())
  payload = {'sub': SUB, 'cognito:groups': ['readonly'], 'iss': ISSUER, 'version': 2,
             'client_id': CLIENT_ID, 'token_use': 'access', 'scope': 'openid',
             'auth_time': now, 'exp': now + 3600, 'iat': now, 'jti': 'jti-1', 'username': 'alice'}
  payload.update(claims or {})
  return jwt.encode(payload, key, algorithm=algorithm, headers={'kid': kid})


def forge_unsigned(header, payload, signature='Zm9yZ2Vk'):
  return f'{_b64_json(header)}.{_b64_json(payload)}.{signature}'


# ---------------------------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------------------------

class FakeResponse:
  def __init__(self, status_code, content=b''):
    self.status_code = status_code
    self.content = content


@pytest.fixture
def key_fetches(monkeypatch):
  """Mock the ALB public key endpoint and the Cognito JWKS endpoint, and record the calls"""
  calls = {'alb': [], 'jwks': 0}

  def fake_get(url, timeout=None):
    assert timeout is not None, 'The ALB key fetch must have a timeout'
    calls['alb'].append(url)
    if url == f'https://public-keys.auth.elb.{REGION}.amazonaws.com/{ALB_KID}':
      return FakeResponse(200, ALB_PUBLIC_PEM)
    return FakeResponse(404)

  def fake_fetch_data(self):
    assert self.uri == f'{ISSUER}/.well-known/jwks.json'
    calls['jwks'] += 1
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(COGNITO_KEY.public_key()))
    jwk.update({'kid': COGNITO_KID, 'alg': 'RS256', 'use': 'sig'})
    return {'keys': [jwk]}

  monkeypatch.setattr(auth.requests, 'get', fake_get)
  monkeypatch.setattr(jwt.PyJWKClient, 'fetch_data', fake_fetch_data)
  return calls


class NullAccessLogger:
  def log_http_request(self, response):
    pass


@pytest.fixture
def client(key_fetches, monkeypatch):
  """Flask test client with a route protected by `main.login_required`"""
  clients = ClientList()
  clients.add('auth', auth.RequestAuthenticator(
    region=REGION, alb_arn=ALB_ARN, user_pool_id=USER_POOL_ID, client_id=CLIENT_ID,
    claim_user='username', claim_groups='cognito:groups'))
  clients.add('access_logger', NullAccessLogger())
  monkeypatch.setattr(main, 'client', clients)

  app = flask.Flask('test')

  @app.route('/protected')
  @main.login_required
  def protected():
    return flask.jsonify(user=g.user, groups=g.groups)

  return app.test_client()


def get(client, data=None, access=None):
  headers = {}
  if data is not None:
    headers['X-Amzn-Oidc-Data'] = data
  if access is not None:
    headers['X-Amzn-Oidc-Accesstoken'] = access
  return client.get('/protected', headers=headers)


# ---------------------------------------------------------------------------------------------
# Valid requests
# ---------------------------------------------------------------------------------------------

def test_valid_pair_sets_user_and_groups(client, key_fetches):
  response = get(client, make_alb_token(), make_access_token({'cognito:groups': ['admin', 'readonly']}))
  assert response.status_code == 200
  assert response.get_json() == {'user': 'alice', 'groups': ['admin', 'readonly']}


def test_alb_token_has_padding(client):
  """The ALB pads its segments with `=`. Make sure the test token reproduces it and is accepted"""
  token = make_alb_token({'username': 'bob'})
  assert '=' in token
  response = get(client, token, make_access_token({'username': 'bob'}))
  assert response.status_code == 200
  assert response.get_json()['user'] == 'bob'


def test_user_without_groups(client):
  access = make_access_token()
  claims = jwt.decode(access, options={'verify_signature': False})
  del claims['cognito:groups']
  response = get(client, make_alb_token(), jwt.encode(claims, COGNITO_KEY, algorithm='RS256', headers={'kid': COGNITO_KID}))
  assert response.status_code == 200
  assert response.get_json() == {'user': 'alice', 'groups': []}


def test_user_name_comes_from_alb_token(client):
  response = get(client, make_alb_token({'username': 'alice'}), make_access_token({'username': 'mallory'}))
  assert response.get_json()['user'] == 'alice'


def test_keys_are_cached(client, key_fetches):
  for _ in range(3):
    assert get(client, make_alb_token(), make_access_token()).status_code == 200
  assert len(key_fetches['alb']) == 1
  assert key_fetches['jwks'] == 1


# ---------------------------------------------------------------------------------------------
# Unsigned and forged X-Amzn-Oidc-Data tokens
# ---------------------------------------------------------------------------------------------

def test_unsigned_forged_header_rejected(client):
  """A token with an invalid signature, an admin group and an expired exp is rejected in either header"""
  claims = {'sub': SUB, 'username': 'attacker', 'cognito:groups': ['admin'], 'exp': 1}
  encoded_claims = base64.b64encode(json.dumps(claims).encode()).decode()
  forged = f'header.{encoded_claims}.garbage-sig'
  assert get(client, forged, forged).status_code == 401
  assert get(client, data=forged).status_code == 401
  assert get(client, access=forged).status_code == 401


def test_unsigned_forged_header_rejected_by_app(key_fetches, monkeypatch):
  """The same unsigned token is rejected by the real Flask application and its error handler"""
  clients = ClientList()
  clients.add('auth', auth.RequestAuthenticator(REGION, ALB_ARN, USER_POOL_ID, CLIENT_ID, 'username', 'cognito:groups'))
  clients.add('access_logger', NullAccessLogger())
  monkeypatch.setattr(main, 'client', clients)
  claims = base64.b64encode(json.dumps({'username': 'attacker', 'cognito:groups': ['admin'], 'exp': 1}).encode()).decode()
  forged = f'header.{claims}.garbage-sig'
  for path in ('/', '/aws/me', '/app/explorer.html'):
    response = main.app.test_client().get(path, headers={'X-Amzn-Oidc-Data': forged, 'X-Amzn-Oidc-Accesstoken': forged})
    assert response.status_code == 401, path


def test_forged_signature_with_correct_header(client):
  header = {'kid': ALB_KID, 'alg': 'ES256', 'signer': ALB_ARN, 'exp': int(time.time()) + 60}
  payload = {'sub': SUB, 'username': 'attacker', 'exp': int(time.time()) + 60}
  assert get(client, forge_unsigned(header, payload), make_access_token()).status_code == 401


def test_alb_token_signed_by_another_key(client):
  assert get(client, make_alb_token(key=OTHER_EC_KEY), make_access_token()).status_code == 401


def test_alb_token_tampered_payload(client):
  token = make_alb_token()
  header, _, signature = token.split('.')
  tampered = f"{header}.{_b64_json({'sub': SUB, 'username': 'admin', 'exp': int(time.time()) + 60})}.{signature}"
  assert get(client, tampered, make_access_token()).status_code == 401


def test_alb_token_alg_none(client):
  header = {'kid': ALB_KID, 'alg': 'none', 'signer': ALB_ARN}
  payload = {'sub': SUB, 'username': 'attacker', 'exp': int(time.time()) + 60}
  assert get(client, forge_unsigned(header, payload, signature=''), make_access_token()).status_code == 401


def test_alb_token_hs256_key_confusion(client):
  """HS256 signed with the ALB public key as the HMAC secret must not be accepted"""
  header = {'kid': ALB_KID, 'alg': 'HS256', 'signer': ALB_ARN}
  payload = {'sub': SUB, 'username': 'attacker', 'exp': int(time.time()) + 60}
  signing_input = f'{_b64_json(header)}.{_b64_json(payload)}'
  import hashlib, hmac
  signature = hmac.new(ALB_PUBLIC_PEM, signing_input.encode(), hashlib.sha256).digest()
  assert get(client, f'{signing_input}.{_b64(signature)}', make_access_token()).status_code == 401


def test_alb_token_expired_payload(client):
  token = make_alb_token({'exp': int(time.time()) - 3600})
  assert get(client, token, make_access_token()).status_code == 401


def test_alb_token_expired_header(client):
  token = make_alb_token(header={'exp': int(time.time()) - 3600})
  assert get(client, token, make_access_token()).status_code == 401


def test_alb_token_without_exp(client):
  now = int(time.time())
  header = {'kid': ALB_KID, 'alg': 'ES256', 'signer': ALB_ARN}
  payload = {'sub': SUB, 'username': 'alice'}
  signing_input = f'{_b64_json(header)}.{_b64_json(payload)}'
  signature = jwt.algorithms.ECAlgorithm(jwt.algorithms.ECAlgorithm.SHA256).sign(signing_input.encode(), ALB_KEY)
  assert get(client, f'{signing_input}.{_b64(signature)}', make_access_token()).status_code == 401


def test_alb_token_within_leeway(client):
  token = make_alb_token({'exp': int(time.time()) - 5}, header={'exp': int(time.time()) - 5})
  assert get(client, token, make_access_token()).status_code == 200


def test_wrong_signer_arn(client, key_fetches):
  token = make_alb_token(header={'signer': OTHER_ALB_ARN})
  assert get(client, token, make_access_token()).status_code == 401
  # The signer is checked before any key is fetched
  assert key_fetches['alb'] == []


def test_signer_prefix_is_not_enough(client):
  token = make_alb_token(header={'signer': ALB_ARN + 'x'})
  assert get(client, token, make_access_token()).status_code == 401


def test_kid_cannot_alter_key_url(client, key_fetches):
  token = make_alb_token(header={'kid': '../../evil.example.com/key'})
  assert get(client, token, make_access_token()).status_code == 401
  assert key_fetches['alb'] == []


def test_unknown_kid(client, key_fetches):
  token = make_alb_token(header={'kid': '00000000-0000-0000-0000-000000000000'})
  assert get(client, token, make_access_token()).status_code == 401


def test_key_fetch_failure(client, monkeypatch):
  def failing_get(url, timeout=None):
    raise auth.requests.ConnectTimeout()
  monkeypatch.setattr(auth.requests, 'get', failing_get)
  assert get(client, make_alb_token(), make_access_token()).status_code == 401


def test_alb_token_wrong_client_in_header(client):
  token = make_alb_token(header={'client': 'otherclient'})
  assert get(client, token, make_access_token()).status_code == 401


# ---------------------------------------------------------------------------------------------
# X-Amzn-Oidc-Accesstoken
# ---------------------------------------------------------------------------------------------

def test_missing_headers(client):
  assert get(client).status_code == 401
  assert get(client, data=make_alb_token()).status_code == 401
  assert get(client, access=make_access_token()).status_code == 401


def test_access_token_unsigned(client):
  header = {'kid': COGNITO_KID, 'alg': 'RS256'}
  payload = jwt.decode(make_access_token({'cognito:groups': ['admin']}), options={'verify_signature': False})
  assert get(client, make_alb_token(), forge_unsigned(header, payload)).status_code == 401


def test_access_token_alg_none(client):
  header = {'kid': COGNITO_KID, 'alg': 'none'}
  payload = jwt.decode(make_access_token({'cognito:groups': ['admin']}), options={'verify_signature': False})
  assert get(client, make_alb_token(), forge_unsigned(header, payload, signature='')).status_code == 401


def test_access_token_signed_by_another_key(client):
  access = make_access_token({'cognito:groups': ['admin']}, key=OTHER_RSA_KEY)
  assert get(client, make_alb_token(), access).status_code == 401


def test_access_token_tampered_groups(client):
  header, _, signature = make_access_token().split('.')
  payload = jwt.decode(make_access_token(), options={'verify_signature': False})
  payload['cognito:groups'] = ['admin']
  tampered = f"{header}.{_b64_json(payload).rstrip('=')}.{signature}"
  assert get(client, make_alb_token(), tampered).status_code == 401


def test_access_token_expired(client):
  access = make_access_token({'exp': int(time.time()) - 3600})
  assert get(client, make_alb_token(), access).status_code == 401


@pytest.mark.parametrize('claims', [
  {'iss': 'https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Other'},
  {'iss': ISSUER + 'x'},
  {'client_id': 'otherclient'},
  {'token_use': 'id'},
])
def test_access_token_wrong_claims(client, claims):
  assert get(client, make_alb_token(), make_access_token(claims)).status_code == 401


def test_access_token_missing_token_use(client):
  payload = jwt.decode(make_access_token(), options={'verify_signature': False})
  del payload['token_use']
  access = jwt.encode(payload, COGNITO_KEY, algorithm='RS256', headers={'kid': COGNITO_KID})
  assert get(client, make_alb_token(), access).status_code == 401


def test_mismatched_sub(client):
  access = make_access_token({'sub': 'ffffffff-0000-0000-0000-000000000000', 'cognito:groups': ['admin']})
  assert get(client, make_alb_token(), access).status_code == 401


def test_groups_must_be_a_list(client):
  assert get(client, make_alb_token(), make_access_token({'cognito:groups': 'admin'})).status_code == 401


# ---------------------------------------------------------------------------------------------
# Logging and configuration
# ---------------------------------------------------------------------------------------------

def test_rejection_is_logged_without_token(client, caplog):
  token = make_alb_token(header={'signer': OTHER_ALB_ARN})
  access = make_access_token()
  with caplog.at_level(logging.WARNING):
    assert get(client, token, access).status_code == 401
  assert 'Unexpected ALB token signer' in caplog.text
  for value in (token, access, token.split('.')[1], OTHER_ALB_ARN):
    assert value not in caplog.text


@pytest.mark.parametrize('kwargs', [
  {'alb_arn': ''},
  {'alb_arn': 'not-an-arn'},
  {'user_pool_id': ''},
  {'client_id': ''},
  {'region': ''},
])
def test_invalid_configuration_fails(kwargs):
  config = dict(region=REGION, alb_arn=ALB_ARN, user_pool_id=USER_POOL_ID, client_id=CLIENT_ID,
                claim_user='username', claim_groups='cognito:groups')
  config.update(kwargs)
  with pytest.raises(AssertionError):
    auth.RequestAuthenticator(**config)


def test_missing_environment_variable_fails(monkeypatch):
  from research_pacs.website.env import get_env
  env_vars = {
    'AWS_REGION': REGION, 'RPACS_SQS_QUEUE_URL': 'q', 'RPACS_POSTGRESQL_HOSTNAME': 'h',
    'RPACS_POSTGRESQL_USERNAME': 'u', 'RPACS_POSTGRESQL_PASSWORD': 'p', 'RPACS_POSTGRESQL_DB_NAME': 'd',
    'RPACS_ORTHANC_HOSTNAME': 'http://orthanc', 'RPACS_ORTHANC_USERNAME': 'u', 'RPACS_ORTHANC_PASSWORD': 'p',
    'RPACS_PERMISSIONS_FILE': 'f', 'RPACS_LOG_FILE': 'l', 'RPACS_USER_GUIDE_URL': 'g', 'RPACS_SIGN_OUT_URL': 's',
    'RPACS_ALB_ARN': ALB_ARN, 'RPACS_COGNITO_USER_POOL_ID': USER_POOL_ID, 'RPACS_COGNITO_CLIENT_ID': CLIENT_ID,
  }
  for name, value in env_vars.items():
    monkeypatch.setenv(name, value)
  assert get_env().alb_arn == ALB_ARN
  for name in ('RPACS_ALB_ARN', 'RPACS_COGNITO_USER_POOL_ID', 'RPACS_COGNITO_CLIENT_ID'):
    monkeypatch.delenv(name)
    with pytest.raises(Exception, match=name):
      get_env()
    monkeypatch.setenv(name, env_vars[name])
