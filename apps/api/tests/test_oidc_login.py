"""Sign-in through an OpenID Connect provider (#748).

A provider answers in place of `httpx.request`, with real keys, so the id_token
checks run for real. The accounts live in the real Postgres: the unique
constraint is what keeps one login from opening two accounts.
"""
import base64
import hashlib
import logging
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from sqlalchemy import update
from sqlalchemy.orm import Session

from apps.api.config import settings
from apps.api.models.user import User, UserStatus
from apps.api.routers import auth as auth_router, oidc as oidc_router
from apps.api.services import oidc_service, redis_service
from apps.api.services.auth_service import create_access_token, create_refresh_token, decode_token

ISSUER = "https://id.example.com/realm"
CLIENT_ID = "freeframe"
CODE = "one-time-code"
ACCESS_TOKEN = "the-access-token"


def _rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


KEY, OTHER_KEY = _rsa_key(), _rsa_key()


def _jwk(key, kid="k1", **extra):
    algorithm = jwt.algorithms.RSAAlgorithm if isinstance(key, rsa.RSAPrivateKey) else jwt.algorithms.ECAlgorithm
    return {**algorithm.to_jwk(key.public_key(), as_dict=True), "kid": kid, "use": "sig", **extra}


class Provider:
    """What the identity provider answers. Tests change one thing about it."""

    def __init__(self):
        self.metadata = {
            "issuer": ISSUER,
            "authorization_endpoint": f"{ISSUER}/authorize",
            "token_endpoint": f"{ISSUER}/token",
            "jwks_uri": f"{ISSUER}/jwks",
        }
        self.keys = [_jwk(KEY)]
        self.claims = {}
        self.signing = {"key": KEY, "algorithm": "RS256", "headers": {"kid": "k1"}}
        self.nonce = None
        self.challenge = None
        self.token_answer = None
        self.userinfo = {}
        self.down = None
        self.during_exchange = lambda: None
        self.requests = []

    def id_token(self):
        now = int(time.time())
        claims = {
            "iss": ISSUER, "sub": "alice", "aud": CLIENT_ID, "nonce": self.nonce,
            "iat": now, "exp": now + 300, **self.claims,
        }
        return jwt.encode({k: v for k, v in claims.items() if v is not None}, **self.signing)

    def request(self, method, url, *, timeout, follow_redirects, data=None, auth=None, headers=None):
        self.requests.append((method, url, data, auth))
        assert timeout and not follow_redirects
        path = url.removeprefix(ISSUER)
        if self.down and path == self.down[0]:
            if isinstance(self.down[1], Exception):
                raise self.down[1]
            return self.down[1]
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json=self.metadata)
        if path == "/jwks":
            return httpx.Response(200, json={"keys": self.keys})
        if path == "/userinfo":
            assert (method, headers) == ("GET", {"Authorization": f"Bearer {ACCESS_TOKEN}"})
            return httpx.Response(200, json={k: v for k, v in self.userinfo.items() if v is not None})
        assert (method, path) == ("POST", "/token")
        self.during_exchange()
        if self.token_answer:
            return self.token_answer
        digest = hashlib.sha256(data["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == self.challenge
        assert data["grant_type"] == "authorization_code" and data["code"] == CODE
        assert data["redirect_uri"] == "http://localhost:3000/login/oidc"
        return httpx.Response(200, json={"id_token": self.id_token(), "access_token": ACCESS_TOKEN})

    def fetched(self, path):
        return sum(1 for _, url, _, _ in self.requests if url == ISSUER + path)


@pytest.fixture
def provider(monkeypatch):
    fake = Provider()
    monkeypatch.setattr(oidc_service.httpx, "request", fake.request)
    monkeypatch.setattr(oidc_service, "_documents", {})
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "oidc_client_secret", "")
    monkeypatch.setattr(settings, "frontend_url", "http://localhost:3000")
    return fake


@pytest.fixture
def db():
    """A real session whose commits and rollbacks stay inside one outer transaction."""
    from apps.api.database import engine
    with engine.connect() as conn:
        outer = conn.begin()
        with Session(bind=conn, join_transaction_mode="create_savepoint") as session:
            yield session
        outer.rollback()


class FakeRedis:
    """Just enough of redis for the mailed codes."""

    def __init__(self):
        self.data, self.ttl = {}, {}

    def setex(self, key, ttl, value):
        self.data[key], self.ttl[key] = str(value), ttl

    def get(self, key):
        return self.data.get(key)

    def delete(self, key):
        self.data.pop(key, None)

    def incr(self, key):
        self.data[key] = str(int(self.data.get(key, 0)) + 1)

    def expire(self, key, ttl):
        self.ttl[key] = ttl


@pytest.fixture(autouse=True)
def codes(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(redis_service, "get_redis", lambda: fake)
    monkeypatch.setattr("apps.api.middleware.rate_limit.check_rate_limit", lambda *_: (True, 0))
    return fake


@pytest.fixture(autouse=True)
def mails(monkeypatch):
    """What is handed to the mail queue: (task name, recipient, other arguments)."""
    sent = []
    for module in (auth_router, oidc_router, oidc_service):
        monkeypatch.setattr(
            module, "send_task_safe",
            lambda task, to, *args: sent.append((task.__name__, to, args)),
        )
    return sent


@pytest.fixture
def api(db):
    from fastapi.testclient import TestClient
    from apps.api.database import get_db
    with patch("apps.api.services.s3_service.ensure_bucket_exists"), \
         patch("apps.api.services.s3_service.get_s3_client", return_value=MagicMock()):
        from apps.api.main import app
        app.dependency_overrides[get_db] = lambda: db
        yield TestClient(app, raise_server_exceptions=False)
        app.dependency_overrides.clear()


@pytest.fixture
def person(db):
    def make(subject=None, issuer=ISSUER, **fields):
        user = User(
            email=f"oidc-{uuid.uuid4()}@example.com", name="Person",
            oidc_issuer=issuer if subject else None, oidc_subject=subject, **fields,
        )
        db.add(user)
        db.commit()
        return user
    return make


def bearer(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.token_version)}"}


def mailed_code(api, headers):
    """Ask for the code that connecting wants, and read it out of the mail."""
    with patch.object(oidc_router, "send_task_safe") as send:
        assert api.post("/auth/oidc/connect-code", headers=headers).status_code == 204
    return send.call_args.args[2]


def start(api, purpose="login", headers=None):
    body = {"purpose": purpose}
    if purpose == "connect":
        body["email_code"] = mailed_code(api, headers)
    return api.post("/auth/oidc/start", json=body, headers=headers)


def begin(api, provider, purpose="login", headers=None):
    """Start an attempt; returns what the browser posts once the provider sends it back."""
    answer = start(api, purpose, headers)
    assert answer.status_code == 200, answer.text
    query = dict(parse_qsl(urlsplit(answer.json()["authorization_url"]).query))
    provider.nonce, provider.challenge = query["nonce"], query["code_challenge"]
    return {"code": CODE, "state": query["state"], "ticket": answer.json()["ticket"]}


def sign_in(api, provider, **changes):
    return api.post("/auth/oidc/login", json={**begin(api, provider), **changes})


# ── start ────────────────────────────────────────────────────────────────────

def test_start_asks_for_a_code_with_pkce_and_for_the_name(api, provider):
    answer = api.post(
        "/auth/oidc/start", json={"purpose": "login"},
        headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"},
    )
    url = urlsplit(answer.json()["authorization_url"])
    query = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISSUER}/authorize"
    assert query["response_type"] == ["code"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["scope"] == ["openid profile"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["http://localhost:3000/login/oidc"]
    assert query["state"] != query["nonce"]


def test_start_keeps_a_sub_path_and_the_endpoints_own_query(api, provider, monkeypatch):
    monkeypatch.setattr(settings, "frontend_url", "https://example.com/freeframe/")
    provider.metadata["authorization_endpoint"] += "?tenant=a"
    url = api.post("/auth/oidc/start", json={"purpose": "login"}).json()["authorization_url"]
    query = parse_qs(urlsplit(url).query)
    assert query["tenant"] == ["a"]
    assert query["redirect_uri"] == ["https://example.com/freeframe/login/oidc"]


def test_only_connecting_makes_the_provider_ask_who_is_there(api, provider, person):
    def prompt(purpose, headers=None):
        answer = start(api, purpose, headers)
        return parse_qs(urlsplit(answer.json()["authorization_url"]).query).get("prompt")

    assert prompt("connect", bearer(person())) == ["login"]
    assert prompt("login") is None


def test_start_connect_needs_a_session(api, provider):
    assert api.post("/auth/oidc/start", json={"purpose": "connect"}).status_code == 401


# ── login ────────────────────────────────────────────────────────────────────

def test_login_signs_in_the_connected_account(api, provider, person):
    user = person("alice")
    person("bob")
    answer = sign_in(api, provider)
    assert answer.status_code == 200, answer.text
    assert decode_token(answer.json()["access_token"])["sub"] == str(user.id)
    assert decode_token(answer.json()["refresh_token"])["type"] == "refresh"


def test_login_gives_the_web_app_its_refresh_cookie_and_refuses_other_origins(api, provider, person):
    person("alice")
    body = begin(api, provider)
    web = {"X-FF-Client": "web", "Sec-Fetch-Site": "same-origin"}
    assert api.post("/auth/oidc/login", json=body, headers={**web, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    answer = api.post("/auth/oidc/login", json=body, headers=web)
    assert "refresh_token" not in answer.json()
    assert "__Host-ff_refresh_token=" in answer.headers["set-cookie"]


def test_an_equal_email_address_does_not_connect_anyone(api, provider, person):
    user = person()
    provider.claims = {"email": user.email, "email_verified": True, "sub": user.email}
    answer = sign_in(api, provider)
    assert answer.status_code == 403
    assert answer.json()["detail"]["code"] == "oidc_not_connected"


def test_a_connection_made_at_another_issuer_does_not_count(api, provider, person):
    user = person("alice", issuer="https://old.example.com")
    assert sign_in(api, provider).status_code == 403
    assert api.get("/auth/me", headers=bearer(user)).json()["oidc_connected"] is False


@pytest.mark.parametrize("fields, status", [
    ({"status": UserStatus.deactivated}, 403),
    ({"status": UserStatus.pending_invite}, 403),
    ({"status": UserStatus.pending_invite, "email_verified": True}, 200),
    ({"deleted_at": datetime.now(timezone.utc)}, 403),
])
def test_login_follows_the_account_status(api, provider, person, fields, status):
    person("alice", **fields)
    answer = sign_in(api, provider)
    assert answer.status_code == status, answer.text
    assert ("access_token" in answer.json()) is (status == 200)


def test_login_does_not_accept_an_open_invite(api, provider, person):
    user = person("alice", status=UserStatus.pending_invite)
    assert "pending invite" in sign_in(api, provider).json()["detail"]
    assert user.status == UserStatus.pending_invite and not user.email_verified


# ── the id_token ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("claims", [
    {"nonce": "someone-elses"},
    {"nonce": None},
    {"iss": "https://id.example.com/other"},
    {"iss": None},
    {"aud": "another-client"},
    {"aud": None},
    {"aud": [CLIENT_ID, "another-client"]},
    {"aud": [CLIENT_ID, "another-client"], "azp": "another-client"},
    {"azp": "another-client"},
    {"exp": 1_700_000_000},
    {"exp": None},
    {"iat": None},
    {"sub": None},
    {"sub": ""},
    {"sub": "a" * 256},
], ids=lambda claims: str(claims)[:60])
def test_an_id_token_with_a_bad_claim_is_refused(api, provider, person, claims):
    person("alice")
    person("a" * 255)
    provider.claims = claims
    answer = sign_in(api, provider)
    assert answer.status_code == 400
    assert answer.json() == {"detail": oidc_service.REFUSED_DETAIL}


@pytest.mark.parametrize("claims", [
    {"azp": CLIENT_ID},
    {"aud": [CLIENT_ID]},
    {"aud": [CLIENT_ID, "another-client"], "azp": CLIENT_ID},
], ids=lambda claims: str(claims)[:60])
def test_an_id_token_for_several_audiences_names_this_client(api, provider, person, claims):
    person("alice")
    provider.claims = claims
    assert sign_in(api, provider).status_code == 200


@pytest.mark.parametrize("claim, seconds, status", [
    ("exp", -30, 200), ("exp", -120, 400), ("iat", 30, 200), ("iat", 120, 400),
])
def test_the_clocks_may_differ_by_a_minute(api, provider, person, claim, seconds, status):
    person("alice")
    provider.claims = {claim: int(time.time()) + seconds}
    assert sign_in(api, provider).status_code == status


def test_an_id_token_signed_with_another_key_is_refused(api, provider, person):
    person("alice")
    provider.signing["key"] = OTHER_KEY
    assert sign_in(api, provider).status_code == 400


@pytest.mark.parametrize("algorithm, key", [("none", None), ("HS256", "k" * 64)])
def test_unsigned_and_hmac_tokens_are_refused(api, provider, person, algorithm, key):
    person("alice")
    # The published set even offers the shared key, the worst case for HMAC.
    secret = base64.urlsafe_b64encode(b"k" * 64).rstrip(b"=").decode()
    provider.keys = [{"kty": "oct", "k": secret, "kid": "k1"}]
    provider.signing.update(key=key, algorithm=algorithm)
    assert sign_in(api, provider).status_code == 400


def test_an_elliptic_curve_key_works(api, provider, person):
    person("alice")
    key = ec.generate_private_key(ec.SECP256R1())
    provider.keys = [_jwk(KEY), _jwk(key, kid="k2", alg="ES256")]
    provider.signing.update(key=key, algorithm="ES256", headers={"kid": "k2"})
    assert sign_in(api, provider).status_code == 200


def test_without_a_kid_the_key_has_to_be_the_only_one(api, provider, person):
    person("alice")
    provider.signing["headers"] = {}
    provider.keys = [_jwk(KEY), _jwk(OTHER_KEY, kid="enc", use="enc")]
    assert sign_in(api, provider).status_code == 200
    provider.keys = [_jwk(KEY), _jwk(OTHER_KEY, kid="k2")]
    oidc_service._documents.clear()
    assert sign_in(api, provider).status_code == 400


@pytest.mark.parametrize("new_kid", ["k1", "k2"])
def test_a_key_change_is_picked_up_without_waiting_for_the_cache(api, provider, person, new_kid):
    person("alice")
    assert sign_in(api, provider).status_code == 200
    assert sign_in(api, provider).status_code == 200
    assert provider.fetched("/jwks") == provider.fetched("/.well-known/openid-configuration") == 1

    provider.keys = [_jwk(OTHER_KEY, kid=new_kid)]
    provider.signing.update(key=OTHER_KEY, headers={"kid": new_kid})
    assert sign_in(api, provider).status_code == 200
    assert provider.fetched("/jwks") == 2


# ── state and ticket ─────────────────────────────────────────────────────────

def test_a_ticket_lasts_ten_minutes(api, provider):
    expires = decode_token(begin(api, provider)["ticket"])["exp"]
    assert 595 <= expires - time.time() <= 600


def _forged_ticket(body, **changes):
    claims = jwt.decode(body["ticket"], options={"verify_signature": False})
    return jwt.encode({**claims, **changes}, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def test_a_wrong_state_is_refused_before_the_code_is_spent(api, provider, person):
    person("alice")
    answer = sign_in(api, provider, state="attackers-state")
    assert answer.status_code == 400
    assert answer.json() == {"detail": oidc_service.EXPIRED_DETAIL}
    assert provider.fetched("/token") == 0


@pytest.mark.parametrize("changes", [
    {"exp": 1_700_000_000}, {"type": "access"}, {"type": "refresh"}, {"purpose": "connect"},
], ids=lambda claims: str(claims)[:60])
def test_a_stale_or_misused_ticket_is_refused(api, provider, person, changes):
    person("alice")
    body = begin(api, provider)
    answer = api.post("/auth/oidc/login", json={**body, "ticket": _forged_ticket(body, **changes)})
    assert answer.status_code == 400
    assert provider.fetched("/token") == 0


def test_a_ticket_signed_with_another_secret_is_refused(api, provider, person):
    person("alice")
    body = begin(api, provider)
    claims = jwt.decode(body["ticket"], options={"verify_signature": False})
    body["ticket"] = jwt.encode(claims, "x" * 64, algorithm="HS256")
    assert api.post("/auth/oidc/login", json=body).status_code == 400


def test_a_ticket_is_no_session_and_a_session_is_no_ticket(api, provider, person):
    user = person("alice")
    body = begin(api, provider, "connect", bearer(user))
    # Even with a `sub`, so that only the type stands between it and a session.
    ticket = _forged_ticket(body, sub=str(user.id))
    assert api.get("/auth/me", headers={"Authorization": f"Bearer {ticket}"}).status_code == 401
    assert api.post("/auth/refresh", json={"refresh_token": ticket}).status_code == 401
    for make in (create_access_token, create_refresh_token):
        answer = api.post("/auth/oidc/login", json={**body, "ticket": make(str(user.id))})
        assert answer.status_code == 400


# ── the mailed code ──────────────────────────────────────────────────────────

def ask_to_connect(api, user, code):
    return api.post("/auth/oidc/start", json={"purpose": "connect", "email_code": code}, headers=bearer(user))


def other_than(code):
    return str(int(code) % 900_000 + 100_000)


def test_connecting_starts_with_the_code_mailed_to_the_account(api, provider, person, mails, codes):
    user = person()
    assert api.post("/auth/oidc/connect-code", headers=bearer(user)).status_code == 204
    [(task, to, (code, minutes))] = mails
    assert (task, to, minutes) == ("send_oidc_connect_code_email", user.email, 10)
    assert list(codes.ttl.values()) == [600]
    assert ask_to_connect(api, user, code).status_code == 200
    assert ask_to_connect(api, user, code).status_code == 400  # it works once


def test_a_session_alone_gets_no_connect_ticket(api, provider, person):
    user = person()

    def refused(**body):
        answer = api.post("/auth/oidc/start", json={"purpose": "connect", **body}, headers=bearer(user))
        # Not a 401: the web app would refresh the session and send it again.
        return answer.status_code == 400 and "ticket" not in answer.json()

    assert refused() and refused(email_code="") and refused(email_code="123456")
    code = mailed_code(api, bearer(user))
    assert refused() and refused(email_code="") and refused(email_code=other_than(code))


def test_the_connect_code_needs_a_session(api, provider, mails):
    assert api.post("/auth/oidc/connect-code").status_code == 401
    assert mails == []


def test_a_code_works_for_its_own_account_only(api, provider, person):
    alice, bob = person(), person()
    code = mailed_code(api, bearer(alice))
    assert ask_to_connect(api, bob, code).status_code == 400
    assert ask_to_connect(api, alice, code).status_code == 200


def test_five_wrong_guesses_end_a_code(api, provider, person):
    user = person()
    code = mailed_code(api, bearer(user))
    for _ in range(5):
        assert ask_to_connect(api, user, other_than(code)).status_code == 400
    assert ask_to_connect(api, user, code).status_code == 400
    assert ask_to_connect(api, user, mailed_code(api, bearer(user))).status_code == 200


@pytest.mark.parametrize("path, action", [("connect-code", "oidc_connect_code"), ("start", "oidc_connect_start")])
def test_codes_and_guesses_are_limited_per_account(api, provider, person, mails, path, action):
    alice, bob = person(), person()
    limits = []

    def check(key, asked, *limit):
        if asked != action:
            return True, 0
        limits.append(limit)
        return key != str(alice.id), 7

    with patch("apps.api.middleware.rate_limit.check_rate_limit", side_effect=check):
        answers = [
            api.post(f"/auth/oidc/{path}", json={"purpose": "connect"}, headers=bearer(user))
            for user in (alice, bob)
        ]
    assert [a.status_code for a in answers] == ([429, 204] if path == "connect-code" else [429, 400])
    assert answers[0].headers["Retry-After"] == "7"
    assert limits == [(5, 600) if path == "connect-code" else (10, 600)] * 2
    assert [to for _, to, _ in mails] == ([bob.email] if path == "connect-code" else [])


def test_a_request_over_the_limit_leaves_the_mailed_code_as_it_is(api, provider, person):
    user = person()
    code = mailed_code(api, bearer(user))
    with patch(
        "apps.api.middleware.rate_limit.check_rate_limit",
        side_effect=lambda key, action, *limits: (action != "oidc_connect_code", 7),
    ):
        assert api.post("/auth/oidc/connect-code", headers=bearer(user)).status_code == 429
    assert ask_to_connect(api, user, code).status_code == 200


def test_sign_in_codes_and_connect_codes_are_apart(api, provider, person):
    user = person()

    def sign_in_with(code):
        return api.post("/auth/verify-magic-code", json={"email": user.email, "code": code})

    with patch("apps.api.routers.auth.send_task_safe") as send:
        assert api.post("/auth/send-magic-code", json={"email": user.email}).status_code == 200
    sign_in_code = send.call_args.args[2]
    with patch.object(oidc_router, "generate_magic_code", return_value=other_than(sign_in_code)):
        connect_code = mailed_code(api, bearer(user))

    assert sign_in_with(connect_code).status_code == 401
    for _ in range(5):
        assert ask_to_connect(api, user, sign_in_code).status_code == 400
    # Guessed away on this side only: the sign-in code still works.
    assert sign_in_with(sign_in_code).status_code == 200


def test_a_provider_that_is_down_does_not_use_up_the_code(api, provider, person):
    user = person()
    code = mailed_code(api, bearer(user))
    provider.down = ("/.well-known/openid-configuration", httpx.ConnectError("down"))
    assert ask_to_connect(api, user, code).status_code == 503
    provider.down = None
    assert ask_to_connect(api, user, code).status_code == 200


@pytest.mark.parametrize("task, args, says", [
    ("send_oidc_connect_code_email", ("123456", 10), ["123456", "10 minutes", "connect", "never give this code to anyone", "keep a way into your account"]),
    ("send_oidc_connected_email", (), ["now connected", "Disconnect", "Profile"]),
])
def test_the_mails_say_what_happened_and_what_to_do_about_it(task, args, says):
    from apps.api.tasks import email_tasks
    with patch.object(email_tasks, "_send_email", return_value=True) as send, \
         patch.object(email_tasks, "resolve_org_name", return_value="Acme"):
        getattr(email_tasks, task).run("me@example.com", *args)
    to, subject, page, text = send.call_args.args
    assert to == "me@example.com"
    assert "Acme" in subject and "single sign-on" in subject.lower()
    for body in (page, text):
        # Not everyone has a password, so the advice may not depend on one.
        for phrase in [*says, "If this wasn't you", "tell an admin, and change your password if you have one"]:
            assert phrase.lower() in body.lower()
        assert "login code" not in body and "ignore" not in body
    # To be read in the mail itself, not only in its title.
    assert args == () or f'<div class="code">{args[0]}</div>' in page


# ── connect and disconnect ───────────────────────────────────────────────────

def test_connect_sign_in_disconnect(api, provider, person):
    user = person()
    assert api.get("/auth/me", headers=bearer(user)).json()["oidc_connected"] is False
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(user)), headers=bearer(user))
    assert (answer.status_code, answer.content) == (204, b"")
    assert (user.oidc_issuer, user.oidc_subject) == (ISSUER, "alice")
    assert api.get("/auth/me", headers=bearer(user)).json()["oidc_connected"] is True
    assert sign_in(api, provider).status_code == 200

    assert api.post("/auth/oidc/disconnect", headers=bearer(user)).status_code == 204
    assert (user.oidc_issuer, user.oidc_subject) == (None, None)
    assert sign_in(api, provider).status_code == 403


def test_the_owner_hears_of_a_new_connection_only(api, provider, person, mails):
    user, other = person(), person()

    def connect(who):
        answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(who)), headers=bearer(who))
        return answer.status_code

    assert connect(user) == 204
    assert mails == [("send_oidc_connected_email", user.email, ())]
    assert connect(user) == 204  # the same login once more
    assert connect(other) == 409
    assert len(mails) == 1


def test_a_mail_that_cannot_be_sent_does_not_undo_the_connection(api, provider, person, monkeypatch):
    user = person()
    body = begin(api, provider, "connect", bearer(user))
    monkeypatch.setattr(oidc_service, "send_task_safe", MagicMock(side_effect=RuntimeError("no queue")))
    assert api.post("/auth/oidc/connect", json=body, headers=bearer(user)).status_code == 204
    assert user.oidc_subject == "alice"


def test_connect_and_disconnect_need_a_session(api, provider, person):
    body = begin(api, provider, "connect", bearer(person()))
    assert api.post("/auth/oidc/connect", json=body).status_code == 401
    assert api.post("/auth/oidc/disconnect").status_code == 401
    assert provider.fetched("/token") == 0


def test_connect_refuses_the_ticket_of_another_account_or_purpose(api, provider, person):
    alice, bob = person(), person()
    for body in (begin(api, provider, "connect", bearer(alice)), begin(api, provider)):
        assert api.post("/auth/oidc/connect", json=body, headers=bearer(bob)).status_code == 400
    # A login ticket that names the right account is still no connect ticket.
    ticket = _forged_ticket(body, user_id=str(bob.id))
    assert api.post("/auth/oidc/connect", json={**body, "ticket": ticket}, headers=bearer(bob)).status_code == 400
    assert bob.oidc_subject is None


@pytest.mark.parametrize("change", [
    {"deleted_at": datetime.now(timezone.utc)}, {"status": UserStatus.deactivated},
], ids=["deleted", "deactivated"])
def test_connect_looks_again_after_waiting_for_the_provider(api, provider, person, db, change):
    user = person()
    user_id, headers = user.id, bearer(user)
    held = []

    def meanwhile():
        held.append(db.in_transaction())
        # Past the session, as another request would.
        db.get_bind().execute(update(User).where(User.id == user_id).values(**change))

    provider.during_exchange = meanwhile
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", headers), headers=headers)
    assert answer.status_code == 401
    assert held == [False]  # no database connection while the provider answers
    assert user.oidc_subject is None


@pytest.mark.parametrize("path", ["start", "login", "connect"])
def test_the_calls_that_reach_the_provider_are_limited(api, provider, person, path):
    headers = bearer(person())
    body = {"purpose": "login"} if path == "start" else begin(api, provider, path, headers)
    provider.requests.clear()
    with patch(
        "apps.api.middleware.rate_limit.check_rate_limit",
        side_effect=lambda ip, action, *limits: (action != f"oidc_{path}", 7),
    ):
        answer = api.post(f"/auth/oidc/{path}", json=body, headers=headers)
    assert (answer.status_code, answer.headers["Retry-After"]) == (429, "7")
    assert provider.requests == []


def test_a_login_that_is_taken_stays_where_it_is(api, provider, person):
    owner, other = person("alice"), person()
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(other)), headers=bearer(other))
    assert answer.status_code == 409
    assert owner.oidc_subject == "alice"
    assert other.oidc_subject is None


def test_a_connected_account_is_not_moved_to_another_login(api, provider, person):
    user = person("first")
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(user)), headers=bearer(user))
    assert answer.status_code == 409
    assert user.oidc_subject == "first"


def test_a_connection_from_an_earlier_provider_is_replaced(api, provider, person):
    user = person("first", issuer="https://old.example.com")
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(user)), headers=bearer(user))
    assert answer.status_code == 204
    assert (user.oidc_issuer, user.oidc_subject) == (ISSUER, "alice")


def test_deleting_an_account_frees_its_login(api, provider, person):
    admin = person(is_superadmin=True)
    gone = person("alice", status=UserStatus.deactivated)
    assert api.delete(f"/users/{gone.id}", headers=bearer(admin)).status_code == 204
    assert (gone.oidc_issuer, gone.oidc_subject) == (None, None)
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(admin)), headers=bearer(admin))
    assert answer.status_code == 204


def test_deactivating_an_account_forgets_its_login(api, provider, person):
    admin, user = person(is_superadmin=True), person("alice")
    for step in ("deactivate", "reactivate"):
        assert api.patch(f"/admin/users/{user.id}/{step}", headers=bearer(admin)).status_code == 200
        assert (user.oidc_issuer, user.oidc_subject) == (None, None)
    answer = sign_in(api, provider)
    assert (answer.status_code, answer.json()["detail"]["code"]) == (403, "oidc_not_connected")


# ── connecting with the first sign-in ────────────────────────────────────────

TICKET_CODE = "246802"


@pytest.fixture
def named(provider):
    """As Nextcloud does it: the name is in userinfo, not in the id_token."""
    provider.metadata["userinfo_endpoint"] = f"{ISSUER}/userinfo"
    provider.userinfo = {"sub": "alice", "name": "Alice Example"}
    return provider


def offered(api, provider):
    """What a sign-in without an account answers."""
    answer = sign_in(api, provider)
    assert answer.status_code == 403
    return answer.json()["detail"]


def verify(api, user, ticket, code=TICKET_CODE):
    """As the web app, sign in with the code from /auth/send-magic-code, the ticket along with both."""
    return api.post(
        "/auth/verify-magic-code", json={"email": user.email, "code": code, "oidc_ticket": ticket},
        headers={"X-FF-Client": "web", "Sec-Fetch-Site": "same-origin"},
    )


def has_code(user):
    redis_service.store_magic_code(oidc_service.ticket_code_key(user), TICKET_CODE)
    return user


def ask_for_code(api, email, ticket=None):
    body = {"email": email} if ticket is None else {"email": email, "oidc_ticket": ticket}
    return api.post("/auth/send-magic-code", json=body)


def no_session(answer):
    return "access_token" not in answer.text and "set-cookie" not in answer.headers


def test_the_first_sign_in_connects_with_one_mailed_code(api, named, person, mails):
    user = person()
    detail = offered(api, named)
    assert (detail["code"], detail["name"]) == ("oidc_not_connected", "Alice Example")
    assert ask_for_code(api, user.email, detail["connect_ticket"]).status_code == 200
    [(task, to, (code, minutes))] = mails
    assert (task, to, minutes) == ("send_oidc_connect_code_email", user.email, 10)
    mails.clear()
    answer = verify(api, user, detail["connect_ticket"], code)
    assert answer.status_code == 200 and "set-cookie" in answer.headers
    assert decode_token(answer.json()["access_token"])["sub"] == str(user.id)
    assert (user.oidc_issuer, user.oidc_subject) == (ISSUER, "alice")
    assert mails == [("send_oidc_connected_email", user.email, ())]

    named.requests.clear()
    assert decode_token(sign_in(api, named).json()["access_token"])["sub"] == str(user.id)
    assert named.fetched("/userinfo") == 0  # a connected account needs no name


def test_a_name_in_the_id_token_is_enough(api, named):
    named.claims = {"name": "Alice Token"}
    assert offered(api, named)["name"] == "Alice Token"
    assert named.fetched("/userinfo") == 0


@pytest.mark.parametrize("change", [
    {"userinfo": {"sub": "alice"}},
    {"userinfo": {"sub": "alice", "name": ""}},
    {"userinfo": {"sub": "alice", "name": " \u200b\u202e\n"}},
    {"userinfo": {"sub": "alice", "name": "\u3164\u2800"}},
    {"userinfo": {"sub": "alice", "name": "..."}},
    {"userinfo": {"sub": "alice", "name": ["Alice"]}},
    {"userinfo": {"sub": "alice", "preferred_username": "alice"}},
    {"userinfo": {"sub": "bob", "name": "Bob Example"}},
    {"userinfo": {"name": "Alice Example"}},
    {"down": ("/userinfo", httpx.ReadTimeout("slow"))},
    {"down": ("/userinfo", httpx.Response(401, json={"sub": "alice", "name": "Alice Example"}))},
    {"down": ("/userinfo", httpx.Response(302, headers={"location": "/"}))},
    {"down": ("/userinfo", httpx.Response(200, text="a signed answer"))},
    {"metadata": None},
], ids=lambda change: ascii(change)[:70])
def test_a_login_without_a_name_gets_no_connect_ticket(api, named, caplog, change):
    """Nobody could see whose login it is, so it takes the way through the profile."""
    for key, value in change.items():
        setattr(named, key, value or {k: v for k, v in named.metadata.items() if k != "userinfo_endpoint"})
    assert offered(api, named) == oidc_router.NOT_CONNECTED_DETAIL
    assert "gave no name" in caplog.text
    assert "alice" not in caplog.text.lower() and "bob" not in caplog.text.lower()


@pytest.mark.parametrize("name, shown", [
    ("  Alice \n\t Example ", "Alice Example"),
    ("Al\u202eice\x00\u200b", "Alice"),
    ("\u5c71\u7530", "\u5c71\u7530"),
    ("<b>Alice</b>", "<b>Alice</b>"),
    ("a" * 5000, "a" * 100),
    ("Al\ud800ice", "Alice"),
], ids=ascii)
def test_the_name_is_cut_down_to_what_can_be_shown(api, named, name, shown):
    named.claims = {"name": name}
    assert offered(api, named)["name"] == shown


def test_no_connection_is_held_while_the_provider_looks_up_the_name(api, named, db):
    held, answer = [], named.request

    def request(method, url, **kwargs):
        if url.endswith("/userinfo"):
            held.append(db.in_transaction())
        return answer(method, url, **kwargs)

    with patch.object(oidc_service.httpx, "request", request):
        offered(api, named)
    assert held == [False]


def _connect_ticket(**changes):
    claims = jwt.decode(oidc_service.connect_ticket((ISSUER, "alice")), options={"verify_signature": False})
    return jwt.encode({**claims, **changes}, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def test_a_connect_ticket_lasts_ten_minutes():
    assert 595 <= decode_token(_connect_ticket())["exp"] - time.time() <= 600


@pytest.mark.parametrize("ticket", [
    lambda api, provider, user: "",
    lambda api, provider, user: "forged",
    lambda api, provider, user: jwt.encode(decode_token(_connect_ticket()), "x" * 64, algorithm="HS256"),
    lambda api, provider, user: jwt.encode(decode_token(_connect_ticket()), None, algorithm="none"),
    lambda api, provider, user: _connect_ticket(exp=1_700_000_000),
    lambda api, provider, user: _connect_ticket(issuer="https://old.example.com"),
    lambda api, provider, user: begin(api, provider)["ticket"],
    lambda api, provider, user: begin(api, provider, "connect", bearer(user))["ticket"],
    lambda api, provider, user: create_access_token(str(user.id)),
    lambda api, provider, user: create_refresh_token(str(user.id)),
], ids=["empty", "garbage", "another secret", "unsigned", "expired", "another issuer", "login", "connect", "access", "refresh"])
def test_a_bad_connect_ticket_is_refused_and_leaves_the_code_as_it_is(api, named, person, mails, ticket):
    user = person()
    bad = ticket(api, named, user)
    mails.clear()
    assert ask_for_code(api, user.email, bad).status_code == 400 and mails == []
    has_code(user)
    # Whoever asks: nothing about the account, the address or the code.
    for who, code in ((user, TICKET_CODE), (user, "000000"), (User(email="nobody@example.com"), TICKET_CODE)):
        answer = verify(api, who, bad, code)
        assert (answer.status_code, answer.json()) == (400, {"detail": oidc_service.EXPIRED_DETAIL})
        assert no_session(answer)
    assert user.oidc_subject is None
    assert verify(api, user, _connect_ticket()).status_code == 200  # the code still works


def test_a_connect_ticket_is_worth_nothing_elsewhere(api, named, person):
    user = person()
    ticket = _connect_ticket(sub=str(user.id), ver=user.token_version)
    assert api.get("/auth/me", headers={"Authorization": f"Bearer {ticket}"}).status_code == 401
    assert api.post("/auth/refresh", json={"refresh_token": ticket}).status_code == 401
    for purpose in ("login", "connect"):
        body = {**begin(api, named, purpose, bearer(user)), "ticket": ticket}
        assert api.post(f"/auth/oidc/{purpose}", json=body, headers=bearer(user)).status_code == 400


def test_without_single_sign_on_a_connect_ticket_is_refused(api, named, person, monkeypatch):
    user, ticket = has_code(person()), _connect_ticket()
    monkeypatch.setattr(settings, "oidc_client_id", "")
    assert ask_for_code(api, user.email, ticket).status_code == 400
    assert verify(api, user, ticket).status_code == 400
    assert user.oidc_subject is None


def test_a_wrong_code_connects_nothing(api, named, person, mails):
    user = has_code(person())
    answer = verify(api, user, _connect_ticket(), other_than(TICKET_CODE))
    assert answer.status_code == 401 and no_session(answer)
    assert user.oidc_subject is None and mails == []


def test_every_mailed_code_works_for_what_its_mail_says_only(api, named, person, mails):
    user, ticket = person(), _connect_ticket()
    uses = {
        "sign in": lambda code: verify(api, user, None, code).status_code,
        "connect on the sign-in page": lambda code: verify(api, user, ticket, code).status_code,
        "connect in the profile": lambda code: ask_to_connect(api, user, code).status_code,
    }
    assert ask_for_code(api, user.email).status_code == 200
    assert ask_for_code(api, user.email, ticket).status_code == 200
    assert api.post("/auth/oidc/connect-code", headers=bearer(user)).status_code == 204
    codes = dict(zip(uses, [args[0] for _, _, args in mails]))
    assert len(set(codes.values())) == 3
    for purpose, code in codes.items():
        for other, use in uses.items():
            if other != purpose:
                assert use(code) in (400, 401)
    assert user.oidc_subject is None
    for purpose, use in uses.items():
        assert use(codes[purpose]) == 200


def test_the_code_of_another_account_does_not_connect(api, named, person):
    thief, victim = has_code(person()), person()
    assert verify(api, victim, _connect_ticket()).status_code == 401
    assert victim.oidc_subject is None
    assert verify(api, thief, _connect_ticket()).status_code == 200


def test_without_the_session_nobody_uses_up_the_code_of_the_profile(api, named, person):
    user, ticket = person(), _connect_ticket()
    code = mailed_code(api, bearer(user))
    for _ in range(3):
        ask_for_code(api, user.email, ticket)
        for _ in range(6):
            assert verify(api, user, ticket, "000000").status_code == 401
    assert ask_to_connect(api, user, code).status_code == 200


def test_codes_asked_for_with_a_ticket_are_limited_per_account_and_in_silence(api, named, person, mails, monkeypatch):
    user, other, ticket, asked = person(), person(), _connect_ticket(), []

    def check(key, action, *limit):
        asked.append((key, action, *limit))
        return sum(a == asked[-1] for a in asked) <= 5, 7

    monkeypatch.setattr(auth_router, "check_rate_limit", check)
    for _ in range(5):
        assert ask_for_code(api, user.email, ticket).status_code == 200
    last = mails[-1][2][0]
    over = ask_for_code(api, user.email, ticket)
    assert (over.status_code, over.json()) == (200, {"message": "Magic code sent to your email", "email": user.email})
    assert len(mails) == 5
    assert set(asked) == {(str(user.id), "oidc_ticket_code", 5, 600)}
    assert verify(api, user, ticket, last).status_code == 200  # the last one still works

    ask_for_code(api, other.email, ticket)
    ask_for_code(api, user.email)
    assert api.post("/auth/oidc/connect-code", headers=bearer(user)).status_code == 204
    assert [(task, to) for task, to, _ in mails[-3:]] == [
        ("send_oidc_connect_code_email", other.email), ("send_magic_code_email", user.email),
        ("send_oidc_connect_code_email", user.email),
    ]


def test_asking_for_a_code_says_nothing_about_the_address(api, named, person):
    people = [person(**fields).email for fields in (
        {}, {"subject": "bob"}, {"status": UserStatus.deactivated}, {"status": UserStatus.pending_invite},
        {"deleted_at": datetime.now(timezone.utc)},
    )]
    for ticket, status in ((_connect_ticket(), 200), ("forged", 400)):
        answers = []
        for email in (*people, "nobody@example.com"):
            answer = ask_for_code(api, email, ticket)
            answers.append((answer.status_code, answer.text.replace(email, "X")))
        assert len(set(answers)) == 1 and answers[0][0] == status


@pytest.mark.parametrize("who", ["account", "login"])
def test_what_is_connected_already_stays_and_gets_no_session(api, named, person, mails, who):
    user = person("bob") if who == "account" else person()
    owner = person("alice") if who == "login" else None
    # A wrong code first: only the mailbox's owner learns about the conflict.
    assert verify(api, has_code(user), _connect_ticket(), other_than(TICKET_CODE)).status_code == 401
    answer = verify(api, user, _connect_ticket())
    assert answer.status_code == 409 and no_session(answer)
    assert user.oidc_subject == ("bob" if who == "account" else None)
    assert owner is None or owner.oidc_subject == "alice"
    assert mails == []


def test_connecting_the_same_login_twice_signs_in(api, named, person, mails):
    user = person("alice")
    assert verify(api, has_code(user), _connect_ticket()).status_code == 200
    assert mails == []


@pytest.mark.parametrize("fields, status", [
    ({"status": UserStatus.deactivated}, 401), ({"status": UserStatus.pending_invite}, 403),
], ids=["deactivated", "invited"])
def test_an_account_that_cannot_sign_in_is_not_connected(api, named, person, mails, fields, status):
    user = has_code(person(**fields))
    wrong = verify(api, user, _connect_ticket(), other_than(TICKET_CODE))
    assert wrong.status_code == 401
    answer = verify(api, user, _connect_ticket())
    assert answer.status_code == status and no_session(answer)
    assert user.oidc_subject is None and mails == []


def test_signing_in_by_code_alone_is_as_before(api, named, person, mails):
    user = person()
    assert ask_for_code(api, user.email).status_code == 200
    [(task, to, (code, *_))] = mails
    assert (task, to) == ("send_magic_code_email", user.email)
    answer = api.post("/auth/verify-magic-code", json={"email": user.email, "code": code})
    assert answer.status_code == 200
    assert user.oidc_subject is None and len(mails) == 1 and named.requests == []


# ── the provider's side ──────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/.well-known/openid-configuration", "/token"])
@pytest.mark.parametrize("location, logged", [
    ("/index.php/.well-known/openid-configuration?token=s3cret", "'https://id.example.com/index.php/.well-known/openid-configuration'"),
    ("https://admin:s3cret@login.example.com:8443/x?code=s3cret#s3cret", "'https://login.example.com:8443/x'"),
    ("https://login.example.com/a\u2028b\x1b[2Jc", r"'https://login.example.com/a\u2028b\x1b[2Jc'"),
    ("https://[s3cret", "an invalid address"),
], ids=["relative", "secrets", "control characters", "invalid"])
def test_a_redirect_is_not_followed_but_logged(api, provider, person, caplog, path, location, logged):
    person("alice")
    body = begin(api, provider)
    oidc_service._documents.clear()
    provider.down = (path, httpx.Response(301, headers={"location": location.encode()}, text="<html>"))
    answer = api.post("/auth/oidc/login", json=body)
    assert (answer.status_code, answer.json()) == (503, {"detail": oidc_service.UNAVAILABLE_DETAIL})
    [line] = [r.getMessage() for r in caplog.records if r.name == oidc_service.__name__]
    assert f"'{ISSUER}{path}' redirects to {logged} (HTTP 301)" in line
    assert "s3cret" not in line and "\x1b" not in line and "\u2028" not in line


@pytest.mark.parametrize("error, logged, detail", [
    ("access_denied", "access_denied", oidc_service.EXPIRED_DETAIL),
    ("temporarily_unavailable", "temporarily_unavailable", oidc_service.NOT_COMPLETED_DETAIL),
    ("server_error", "server_error", oidc_service.NOT_COMPLETED_DETAIL),
    ("unauthorized_client", "unauthorized_client", oidc_service.NOT_ACCEPTED_DETAIL),
    ("invalid_scope", "invalid_scope", oidc_service.NOT_ACCEPTED_DETAIL),
    ("made up\nERROR forged line", "no standard error code", oidc_service.NOT_ACCEPTED_DETAIL),
])
@pytest.mark.parametrize("purpose", ["login", "connect"])
def test_an_error_from_the_provider_is_logged_and_told_apart(api, provider, person, caplog, purpose, error, logged, detail):
    headers = bearer(person())
    body = {**begin(api, provider, purpose, headers), "code": "", "error": error}
    answer = api.post(f"/auth/oidc/{purpose}", json=body, headers=headers)
    assert (answer.status_code, answer.json()) == (400, {"detail": detail})
    assert [r.getMessage() for r in caplog.records if r.name == oidc_service.__name__] == [
        f"OIDC: the provider sent someone back without a code ({logged})"
    ]
    assert provider.fetched("/token") == 0


@pytest.mark.parametrize("changes", [{"state": "other"}, {"ticket": "forged"}], ids=str)
def test_an_error_without_an_attempt_behind_it_is_not_logged(api, provider, caplog, changes):
    body = {**begin(api, provider), "code": "", "error": "unauthorized_client", **changes}
    assert api.post("/auth/oidc/login", json=body).json() == {"detail": oidc_service.EXPIRED_DETAIL}
    assert "OIDC" not in caplog.text


@pytest.mark.parametrize("answer", [
    httpx.InvalidURL("control character"), httpx.Response(500, json={}), httpx.Response(404, json={}),
    httpx.Response(302, headers={"location": "/"}),
], ids=repr)
def test_an_address_from_the_provider_cannot_forge_a_log_line(api, provider, person, caplog, answer):
    person("alice")
    body = begin(api, provider)
    oidc_service._documents.clear()
    provider.metadata["jwks_uri"] = f"{ISSUER}/keys\nERROR forged line"
    provider.down = ("/keys\nERROR forged line", answer)
    assert api.post("/auth/oidc/login", json=body).status_code == 503
    [line] = [r.getMessage() for r in caplog.records if r.name == oidc_service.__name__]
    assert f"'{ISSUER}/keys\\nERROR forged line'" in line and "\n" not in line


@pytest.mark.parametrize("answer", [
    httpx.ConnectError("down"), httpx.ReadTimeout("slow"),
    httpx.Response(500, json={}), httpx.Response(200, text="<html>"), httpx.Response(200, json=[]),
    httpx.Response(302, headers={"location": "http://169.254.169.254/"}),
    httpx.Response(404, json={}), httpx.Response(200, text="[" * 200_000),
], ids=repr)
def test_an_unreachable_provider_is_reported_as_such(api, provider, person, answer):
    person("alice")
    body = begin(api, provider)
    for path in ("/.well-known/openid-configuration", "/jwks"):
        oidc_service._documents.clear()
        provider.down = (path, answer)
        result = api.post("/auth/oidc/login", json=body)
        assert (result.status_code, result.json()) == (503, {"detail": oidc_service.UNAVAILABLE_DETAIL})


def test_an_unreachable_token_endpoint_is_reported_as_such(api, provider, person):
    person("alice")
    provider.down = ("/token", httpx.ReadTimeout("slow"))
    assert sign_in(api, provider).status_code == 503


@pytest.mark.parametrize("keys", [None, 7, ["not-a-key"]], ids=str)
def test_a_malformed_key_set_is_refused(api, provider, person, keys):
    person("alice")
    provider.keys = keys
    answer = sign_in(api, provider)
    assert (answer.status_code, answer.json()) == (400, {"detail": oidc_service.REFUSED_DETAIL})


@pytest.mark.parametrize("issuer", [ISSUER + "/", "https://evil.example.com", None])
def test_discovery_has_to_name_the_configured_issuer(api, provider, caplog, issuer):
    provider.metadata["issuer"] = issuer
    assert api.post("/auth/oidc/start", json={"purpose": "login"}).status_code == 503
    assert f"'{ISSUER}/.well-known/openid-configuration' names the issuer {issuer!r} and OIDC_ISSUER" in caplog.text


def test_the_client_secret_goes_where_the_provider_takes_it(api, provider, person, monkeypatch):
    person("alice")

    def token_request():
        oidc_service._documents.clear()
        assert sign_in(api, provider).status_code == 200
        _, _, form, auth = next(r for r in reversed(provider.requests) if r[1].endswith("/token"))
        return form.get("client_id"), form.get("client_secret"), auth

    assert token_request() == (CLIENT_ID, None, None)
    monkeypatch.setattr(settings, "oidc_client_secret", "s3cret/+")
    assert token_request() == (None, None, (CLIENT_ID, "s3cret%2F%2B"))
    provider.metadata["token_endpoint_auth_methods_supported"] = ["client_secret_post"]
    assert token_request() == (CLIENT_ID, "s3cret/+", None)


@pytest.mark.parametrize("error, detail", [
    ("invalid_grant", oidc_service.EXPIRED_DETAIL),
    ("invalid_client", oidc_service.REFUSED_DETAIL),
    (CODE, oidc_service.REFUSED_DETAIL),
])
def test_nothing_secret_is_logged_or_answered(api, provider, monkeypatch, caplog, error, detail):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(settings, "oidc_client_secret", "the-client-secret")
    body = begin(api, provider)
    verifier = decode_token(body["ticket"])["verifier"]
    provider.token_answer = httpx.Response(400, json={"error": error, "error_description": f"bad {CODE} {verifier}"})
    refused = api.post("/auth/oidc/login", json=body)
    assert refused.json() == {"detail": detail}
    provider.token_answer = None
    provider.claims = {"nonce": "wrong"}
    assert api.post("/auth/oidc/login", json=body).status_code == 400
    malformed = api.post("/auth/oidc/login", json={"code": CODE, "ticket": body["ticket"]})
    assert malformed.status_code == 422
    assert "refused an id_token" in caplog.text
    for secret in (CODE, verifier, body["ticket"], body["state"], "the-client-secret"):
        assert secret not in caplog.text + refused.text + malformed.text


# ── not configured ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("unset", ["oidc_issuer", "oidc_client_id"])
def test_every_endpoint_is_off_until_configured(api, provider, person, monkeypatch, unset):
    user = person("alice")
    body = begin(api, provider)
    monkeypatch.setattr(settings, unset, "")
    provider.requests.clear()
    for path, payload in (
        ("start", {"purpose": "login"}), ("login", body), ("connect", body), ("disconnect", None),
        ("connect-code", None),
    ):
        assert api.post(f"/auth/oidc/{path}", json=payload, headers=bearer(user)).status_code == 404
    assert user.oidc_subject == "alice"
    assert provider.requests == []


def test_the_default_sign_in_method_can_be_the_provider_only_while_configured(api, provider, person, monkeypatch):
    headers = bearer(person(is_superadmin=True))
    monkeypatch.setattr(settings, "oidc_button_label", "Sign in with Example")
    saved = api.put("/instance/branding", json={"default_login_mode": "oidc"}, headers=headers)
    assert saved.status_code == 200, saved.text
    shown = api.get("/instance/branding").json()
    assert (shown["default_login_mode"], shown["oidc_button_label"]) == ("oidc", "Sign in with Example")
    monkeypatch.setattr(settings, "oidc_button_label", "")
    assert api.get("/instance/branding").json()["oidc_button_label"] == "Sign in with single sign-on"

    assert shown["oidc_button_icon_url"] is None
    monkeypatch.setattr(settings, "oidc_button_icon_url", "https://id.example.com/icon.svg")
    assert api.get("/instance/branding").json()["oidc_button_icon_url"] == "https://id.example.com/icon.svg"

    monkeypatch.setattr(settings, "oidc_issuer", "")
    shown = api.get("/instance/branding").json()
    assert (shown["default_login_mode"], shown["oidc_button_label"]) == ("magic_code", None)
    assert shown["oidc_button_icon_url"] is None
    assert api.put("/instance/branding", json={"default_login_mode": "oidc"}, headers=headers).status_code == 422
