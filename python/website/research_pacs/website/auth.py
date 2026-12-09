# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Verification of the identity headers that the Application Load Balancer (ALB) adds to each request
after it authenticated the user with Amazon Cognito.

* `X-Amzn-Oidc-Data` contains the user claims returned by the Cognito userInfo endpoint (`sub`,
  `username`, user attributes). The ALB signs it with ES256. We verify the signature with the ALB
  public key for the `kid` in the JWT header, and require the `signer` field to be the ARN of this
  stack's ALB.
* `X-Amzn-Oidc-Accesstoken` is the Cognito access token. The ALB passes it through without
  signing it, but Cognito signs it with RS256. It is the only header that contains the
  `cognito:groups` claim, so we verify it against the user pool's JWKS, and require its `sub` to
  be the same as the one in `X-Amzn-Oidc-Data`.

Any missing or invalid token raises `AuthenticationError`. The caller must answer with HTTP 401.

"""

import base64
import binascii
import json
import logging
import re
import threading
import time

import jwt
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

ALB_DATA_HEADER = 'X-Amzn-Oidc-Data'
ACCESS_TOKEN_HEADER = 'X-Amzn-Oidc-Accesstoken'

# Allowed clock skew between the ALB / Cognito and this container, in seconds
DEFAULT_LEEWAY_SECONDS = 30

# Timeout (connect, read) in seconds when fetching public keys
KEY_FETCH_TIMEOUT = (3, 5)

# Maximum number of ALB public keys kept in memory
ALB_KEY_CACHE_MAX_SIZE = 32

# Maximum size of a JWT header value that we try to parse
MAX_TOKEN_LENGTH = 16384

ALB_ARN_PATTERN = re.compile(r'^arn:aws[a-z-]*:elasticloadbalancing:[a-z0-9-]+:\d{12}:loadbalancer/app/[A-Za-z0-9-]+/[0-9a-f]+$')
REGION_PATTERN = re.compile(r'^[a-z]{2}(-[a-z]+)+-\d+$')
USER_POOL_ID_PATTERN = re.compile(r'^[a-z]{2}(-[a-z]+)+-\d+_[0-9A-Za-z]+$')
CLIENT_ID_PATTERN = re.compile(r'^[0-9A-Za-z]+$')
# ALB key IDs are UUIDs. Restricting the characters prevents altering the key URL
KID_PATTERN = re.compile(r'^[0-9A-Za-z-]{1,128}$')


class AuthenticationError(Exception):
  """The request does not carry valid identity tokens. The message is safe to log."""


def _b64url_decode(segment):
  """
  Decode a base64url JWT segment. The ALB adds `=` padding to its JWT segments, which is not
  allowed by RFC 7515 and breaks some JWT parsers. This function accepts segments with or without
  padding, and rejects any character outside of the base64url alphabet.

  """
  stripped = segment.rstrip('=')
  try:
    return base64.b64decode(stripped + '=' * (-len(stripped) % 4), altchars=b'-_', validate=True)
  except (binascii.Error, ValueError):
    raise AuthenticationError('Malformed JWT segment')


def _get_unverified_header(token):
  """Return the JWT header as a dict, without verifying the signature"""
  if len(token) > MAX_TOKEN_LENGTH:
    raise AuthenticationError('JWT too large')
  parts = token.split('.')
  if len(parts) != 3:
    raise AuthenticationError('Malformed JWT')
  try:
    header = json.loads(_b64url_decode(parts[0]))
  except ValueError:
    raise AuthenticationError('Malformed JWT header')
  if not isinstance(header, dict):
    raise AuthenticationError('Malformed JWT header')
  return header


def _check_exp(value, leeway, now):
  """Raise an error unless `value` is a numeric expiration time in the future"""
  try:
    exp = float(value)
  except (TypeError, ValueError):
    raise AuthenticationError('Invalid exp')
  if exp + leeway < now:
    raise AuthenticationError('Token expired')


class ALBKeyProvider:
  """Fetch and cache the ALB public keys used to sign `X-Amzn-Oidc-Data`"""

  def __init__(self, region):
    self._url_prefix = f'https://public-keys.auth.elb.{region}.amazonaws.com/'
    self._keys = {}
    self._lock = threading.Lock()

  def get_key(self, kid):
    with self._lock:
      if kid in self._keys:
        return self._keys[kid]

    try:
      response = requests.get(self._url_prefix + kid, timeout=KEY_FETCH_TIMEOUT)
    except requests.RequestException as e:
      raise AuthenticationError(f'Failed to fetch the ALB public key - {type(e).__name__}')
    if response.status_code != 200:
      raise AuthenticationError(f'Failed to fetch the ALB public key - StatusCode={response.status_code}')
    try:
      key = serialization.load_pem_public_key(response.content)
    except ValueError:
      raise AuthenticationError('Invalid ALB public key')
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
      raise AuthenticationError('Unexpected ALB public key type')

    with self._lock:
      if len(self._keys) >= ALB_KEY_CACHE_MAX_SIZE:
        self._keys.pop(next(iter(self._keys)))
      self._keys[kid] = key
    return key


class CognitoKeyProvider:
  """Fetch and cache the JWKS of the Cognito user pool"""

  def __init__(self, region, user_pool_id):
    self.issuer = f'https://cognito-idp.{region}.amazonaws.com/{user_pool_id}'
    self._jwks_client = jwt.PyJWKClient(
      f'{self.issuer}/.well-known/jwks.json',
      cache_keys=True,
      lifespan=3600,
      timeout=KEY_FETCH_TIMEOUT[1],
    )

  def get_key(self, token):
    try:
      return self._jwks_client.get_signing_key_from_jwt(token).key
    except jwt.PyJWKClientError as e:
      raise AuthenticationError(f'Failed to get the Cognito signing key - {type(e).__name__}')
    except jwt.InvalidTokenError:
      raise AuthenticationError('Malformed access token')


class RequestAuthenticator:
  """Verify the ALB identity headers and return the verified user name and groups"""

  def __init__(self, region, alb_arn, user_pool_id, client_id, claim_user, claim_groups,
               leeway=DEFAULT_LEEWAY_SECONDS, alb_key_provider=None, cognito_key_provider=None):
    assert REGION_PATTERN.match(region or ''), 'AWS region format is incorrect'
    assert ALB_ARN_PATTERN.match(alb_arn or ''), 'ALB ARN format is incorrect'
    assert USER_POOL_ID_PATTERN.match(user_pool_id or ''), 'Cognito user pool ID format is incorrect'
    assert CLIENT_ID_PATTERN.match(client_id or ''), 'Cognito app client ID format is incorrect'
    self._alb_arn = alb_arn
    self._client_id = client_id
    self._claim_user = claim_user
    self._claim_groups = claim_groups
    self._leeway = leeway
    self._alb_keys = alb_key_provider or ALBKeyProvider(region)
    self._cognito_keys = cognito_key_provider or CognitoKeyProvider(region, user_pool_id)
    self._issuer = f'https://cognito-idp.{region}.amazonaws.com/{user_pool_id}'

  def verify_alb_data(self, token):
    """Verify the `X-Amzn-Oidc-Data` JWT and return its claims"""
    header = _get_unverified_header(token)
    if header.get('alg') != 'ES256':
      raise AuthenticationError('Unexpected ALB token algorithm')
    if header.get('signer') != self._alb_arn:
      raise AuthenticationError('Unexpected ALB token signer')
    kid = header.get('kid')
    if not isinstance(kid, str) or not KID_PATTERN.match(kid):
      raise AuthenticationError('Invalid ALB token kid')
    # The ALB also copies the issuer and client ID in the JWT header
    if 'iss' in header and header['iss'] != self._issuer:
      raise AuthenticationError('Unexpected ALB token issuer')
    if 'client' in header and header['client'] != self._client_id:
      raise AuthenticationError('Unexpected ALB token client')

    key = self._alb_keys.get_key(kid)
    try:
      # PyJWT verifies the signature over the segments as received (including the ALB padding),
      # and verifies `exp` if the payload contains it
      claims = jwt.decode(token, key, algorithms=['ES256'], leeway=self._leeway,
                          options={'require': ['sub'], 'verify_aud': False})
    except jwt.InvalidTokenError as e:
      raise AuthenticationError(f'Invalid ALB token - {type(e).__name__}')

    # The ALB documents `exp` as a JWT header field. Require an expiration time in the header or
    # in the payload, and verify every one that is present
    if 'exp' not in header and 'exp' not in claims:
      raise AuthenticationError('ALB token has no exp')
    now = time.time()
    for exp in (header.get('exp'), claims.get('exp')):
      if exp is not None:
        _check_exp(exp, self._leeway, now)
    return claims

  def verify_access_token(self, token):
    """Verify the Cognito access token in `X-Amzn-Oidc-Accesstoken` and return its claims"""
    header = _get_unverified_header(token)
    if header.get('alg') != 'RS256':
      raise AuthenticationError('Unexpected access token algorithm')
    key = self._cognito_keys.get_key(token)
    try:
      claims = jwt.decode(token, key, algorithms=['RS256'], issuer=self._issuer,
                          leeway=self._leeway,
                          options={'require': ['exp', 'iss', 'sub', 'token_use', 'client_id'],
                                   'verify_aud': False})
    except jwt.InvalidTokenError as e:
      raise AuthenticationError(f'Invalid access token - {type(e).__name__}')
    if claims['token_use'] != 'access':
      raise AuthenticationError('Unexpected token_use in access token')
    if claims['client_id'] != self._client_id:
      raise AuthenticationError('Unexpected client_id in access token')
    return claims

  def authenticate(self, headers):
    """
    Verify both identity headers and return a tuple (user, groups).

    Args:
      headers: Request headers (case-insensitive mapping)

    """
    data_token = headers.get(ALB_DATA_HEADER)
    access_token = headers.get(ACCESS_TOKEN_HEADER)
    if not data_token:
      raise AuthenticationError(f'Missing {ALB_DATA_HEADER} header')
    if not access_token:
      raise AuthenticationError(f'Missing {ACCESS_TOKEN_HEADER} header')

    data_claims = self.verify_alb_data(data_token)
    access_claims = self.verify_access_token(access_token)
    if data_claims['sub'] != access_claims['sub']:
      raise AuthenticationError('The sub claims of the ALB token and access token differ')

    # The user name comes from the ALB-signed claims (Cognito userInfo) first. Groups only exist
    # in the access token (`cognito:groups`)
    user = data_claims.get(self._claim_user, access_claims.get(self._claim_user))
    if not isinstance(user, str) or user == '':
      raise AuthenticationError('No user name in the tokens')
    groups = access_claims.get(self._claim_groups, data_claims.get(self._claim_groups, []))
    if not isinstance(groups, list) or not all(isinstance(group, str) for group in groups):
      raise AuthenticationError('Invalid groups claim')
    return user, groups
