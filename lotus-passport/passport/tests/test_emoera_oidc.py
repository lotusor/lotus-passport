"""E时代通行证（emoera）OIDC 接入测试。

覆盖：授权 URL 的 OIDC 参数、PKCE/nonce 生成、令牌交换表单、
RS256 ID Token（JWKS）验签与 Claim 校验、UserInfo sub 一致性，
以及经 /api/v1/oauth/emoera/* 的登录与绑定全链路。
"""
from __future__ import annotations

import json
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test.utils import override_settings
from jwt.algorithms import RSAAlgorithm
from rest_framework.test import APIClient

from passport import providers as prov_module
from passport.models import OAuthAccount, PassportUser
from passport.providers import EmoeraProvider, Identity, default_redirect_uri

CLIENT_ID = "test-emoera-client"
CLIENT_SECRET = "test-emoera-secret"
REGISTERED_CALLBACK = "http://localhost:8081/auth/callback"
ISSUER = "https://accountapi.emoera.com/api"
JWKS_URL = "https://accountapi.emoera.com/api/oidc/jwks"
SPA_CHALLENGE = "A" * 43  # passport<->SPA PKCE challenge（合法长度）


class _Resp:
    def __init__(self, *, payload=None, status_code: int = 200, text: str | None = None):
        self.status_code = status_code
        if text is not None:
            self.text = text
        else:
            self.text = json.dumps(payload)
        self._payload = payload

    def json(self):
        if self._payload is not None:
            return self._payload
        return json.loads(self.text)


def _rsa_keypair(kid: str = "oidc-test-1"):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return private_key, jwk


def _id_token(private_key, *, nonce: str, kid: str = "oidc-test-1", **overrides) -> str:
    now = int(time.time())
    claims = {
        "sub": "e-era-user-1",
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "iat": now,
        "exp": now + 600,
        "nonce": nonce,
        "name": "E时代用户",
        "email": "neo@emoera.test",
    }
    claims.update(overrides)
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": kid})


@pytest.fixture(autouse=True)
def _clear_jwks_cache():
    prov_module._JWKS_CACHE.clear()
    yield
    prov_module._JWKS_CACHE.clear()


def _provider() -> EmoeraProvider:
    return EmoeraProvider(CLIENT_ID, CLIENT_SECRET, REGISTERED_CALLBACK)


# --------------------------------------------------------------------------- #
# unit: authorize URL / PKCE / nonce
# --------------------------------------------------------------------------- #
def test_prepare_oidc_and_authorize_url_shape():
    p = _provider()
    oidc = p.prepare_oidc()
    assert 43 <= len(oidc["code_verifier"]) <= 128
    assert oidc["code_challenge_method"] == "S256"
    assert oidc["nonce"]

    url = p.get_authorize_url("st4te", oidc)
    assert url.startswith("https://account.emoera.com/api/oauth2/authorize?")
    q = parse_qs(urlparse(url).query)
    assert q["response_type"] == ["code"]
    assert q["client_id"] == [CLIENT_ID]
    assert q["redirect_uri"] == [REGISTERED_CALLBACK]
    assert q["scope"] == ["openid profile email"]
    assert q["state"] == ["st4te"]
    assert q["nonce"] == [oidc["nonce"]]
    assert q["code_challenge"] == [oidc["code_challenge"]]
    assert q["code_challenge_method"] == ["S256"]
    # code_verifier 绝不能出现在浏览器可见的授权 URL 里
    assert oidc["code_verifier"] not in url


def test_default_redirect_uri_prefers_registered_callback():
    with override_settings(
        OAUTH_PROVIDERS={
            "emoera": {
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "redirect_uri": REGISTERED_CALLBACK,
            }
        }
    ):
        assert default_redirect_uri("emoera") == REGISTERED_CALLBACK
    with override_settings(OAUTH_PROVIDERS={"github": {"client_id": "a", "client_secret": "b"}}):
        assert default_redirect_uri("github").endswith("/github/callback/")


# --------------------------------------------------------------------------- #
# unit: token exchange
# --------------------------------------------------------------------------- #
def test_exchange_code_posts_form_with_pkce_verifier():
    p = _provider()
    with patch("passport.providers.requests.post") as mpost:
        mpost.return_value = _Resp(
            payload={
                "access_token": "at-1",
                "token_type": "Bearer",
                "expires_in": 7199,
                "id_token": "id-token-1",
                "refresh_token": "rt-1",
                "scope": "openid profile email",
            }
        )
        token, expires_at = p.exchange_code("the-code", {"code_verifier": "v" * 50})

    assert token["access_token"] == "at-1"
    assert expires_at is not None
    args, kwargs = mpost.call_args
    assert args[0] == "https://accountapi.emoera.com/api/oidc/token"
    form = kwargs["data"]
    assert form == {
        "grant_type": "authorization_code",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "code": "the-code",
        "redirect_uri": REGISTERED_CALLBACK,
        "code_verifier": "v" * 50,
    }


def test_exchange_code_surfaces_provider_error_payload():
    p = _provider()
    with patch("passport.providers.requests.post") as mpost:
        mpost.return_value = _Resp(
            status_code=400,
            payload={"code": 400, "message": "无效的授权码或刷新令牌", "data": None},
        )
        with pytest.raises(ValueError, match="无效的授权码或刷新令牌"):
            p.exchange_code("bad", {"code_verifier": "v" * 50})


def test_exchange_code_requires_verifier():
    with pytest.raises(ValueError, match="code_verifier"):
        _provider().exchange_code("bad", None)


# --------------------------------------------------------------------------- #
# unit: ID Token verification + userinfo
# --------------------------------------------------------------------------- #
def test_fetch_identity_verifies_rs256_id_token_and_userinfo():
    private_key, jwk = _rsa_keypair()
    nonce = "nonce-123"
    p = _provider()
    raw_token = {
        "access_token": "at-1",
        "id_token": _id_token(private_key, nonce=nonce),
    }
    with patch("passport.providers.requests.get") as mget:
        mget.side_effect = [
            _Resp(payload={"keys": [jwk]}),  # JWKS
            _Resp(payload={"sub": "e-era-user-1", "name": "E时代用户", "picture": "https://a/p.png"}),
        ]
        ident = p.fetch_identity(raw_token, {"nonce": nonce})

    assert ident.provider_user_id == "e-era-user-1"
    assert ident.nickname == "E时代用户"
    assert ident.avatar == "https://a/p.png"
    assert ident.email == "neo@emoera.test"
    assert mget.call_args_list[0].args[0] == JWKS_URL
    userinfo_call = mget.call_args_list[1]
    assert userinfo_call.args[0] == "https://accountapi.emoera.com/api/oidc/userinfo"
    assert userinfo_call.kwargs["headers"]["Authorization"] == "Bearer at-1"


def test_id_token_wrong_nonce_rejected():
    private_key, jwk = _rsa_keypair()
    p = _provider()
    raw_token = {"access_token": "at-1", "id_token": _id_token(private_key, nonce="other")}
    with patch("passport.providers.requests.get") as mget:
        mget.return_value = _Resp(payload={"keys": [jwk]})
        with pytest.raises(ValueError, match="nonce"):
            p.fetch_identity(raw_token, {"nonce": "expected"})


def test_id_token_wrong_audience_rejected():
    private_key, jwk = _rsa_keypair()
    p = _provider()
    raw_token = {
        "access_token": "at-1",
        "id_token": _id_token(private_key, nonce="n", aud="someone-else"),
    }
    with patch("passport.providers.requests.get") as mget:
        mget.return_value = _Resp(payload={"keys": [jwk]})
        with pytest.raises(ValueError, match="校验失败"):
            p.fetch_identity(raw_token, {"nonce": "n"})


def test_id_token_expired_rejected():
    private_key, jwk = _rsa_keypair()
    p = _provider()
    now = int(time.time())
    raw_token = {
        "access_token": "at-1",
        "id_token": _id_token(private_key, nonce="n", iat=now - 1200, exp=now - 600),
    }
    with patch("passport.providers.requests.get") as mget:
        mget.return_value = _Resp(payload={"keys": [jwk]})
        with pytest.raises(ValueError, match="校验失败"):
            p.fetch_identity(raw_token, {"nonce": "n"})


def test_id_token_hs256_and_tampered_signature_rejected():
    private_key, jwk = _rsa_keypair()
    now = int(time.time())
    claims = {
        "sub": "u",
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "iat": now,
        "exp": now + 600,
        "nonce": "n",
    }
    hs_token = jwt.encode(claims, "x" * 40, algorithm="HS256", headers={"kid": "oidc-test-1"})
    p = _provider()
    with patch("passport.providers.requests.get") as mget:
        mget.return_value = _Resp(payload={"keys": [jwk]})
        with pytest.raises(ValueError, match="RS256"):
            p.fetch_identity({"access_token": "a", "id_token": hs_token}, {"nonce": "n"})

    good = _id_token(private_key, nonce="n")
    head, payload, sig = good.split(".")
    tampered = f"{head}.{payload}.{sig[:-4]}AAAA"
    with patch("passport.providers.requests.get") as mget:
        mget.return_value = _Resp(payload={"keys": [jwk]})
        with pytest.raises(ValueError, match="校验失败"):
            p.fetch_identity({"access_token": "a", "id_token": tampered}, {"nonce": "n"})


def test_unknown_kid_triggers_one_jwks_refresh_then_rejects():
    private_key, jwk = _rsa_keypair("known-kid")
    p = _provider()
    with patch("passport.providers.requests.get") as mget:
        mget.return_value = _Resp(payload={"keys": [jwk]})
        with pytest.raises(ValueError, match="找不到 kid=missing-kid"):
            p.fetch_identity(
                {"access_token": "a", "id_token": _id_token(private_key, nonce="n", kid="missing-kid")},
                {"nonce": "n"},
            )
    # 首次拉取 + 未知 kid 强制刷新一次
    assert mget.call_count == 2


def test_unknown_kid_recovers_after_key_rotation():
    old_key, old_jwk = _rsa_keypair("old-kid")
    new_key, new_jwk = _rsa_keypair("new-kid")
    p = _provider()
    with patch("passport.providers.requests.get") as mget:
        mget.side_effect = [
            _Resp(payload={"keys": [old_jwk]}),        # 首次拉取（缓存里没有 new-kid）
            _Resp(payload={"keys": [old_jwk, new_jwk]}),  # 未知 kid 强制刷新后命中
            _Resp(payload={"sub": "e-era-user-1", "name": "N"}),  # userinfo
        ]
        ident = p.fetch_identity(
            {"access_token": "a", "id_token": _id_token(new_key, nonce="n", kid="new-kid")},
            {"nonce": "n"},
        )
    assert ident.provider_user_id == "e-era-user-1"


def test_userinfo_sub_mismatch_rejected():
    private_key, jwk = _rsa_keypair()
    p = _provider()
    with patch("passport.providers.requests.get") as mget:
        mget.side_effect = [
            _Resp(payload={"keys": [jwk]}),
            _Resp(payload={"sub": "someone-else", "name": "Evil"}),
        ]
        with pytest.raises(ValueError, match="sub"):
            p.fetch_identity(
                {"access_token": "a", "id_token": _id_token(private_key, nonce="n")},
                {"nonce": "n"},
            )


def test_missing_id_token_rejected():
    with pytest.raises(ValueError, match="id_token"):
        _provider().fetch_identity({"access_token": "a"}, {"nonce": "n"})


# --------------------------------------------------------------------------- #
# flow: /api/v1/oauth/emoera/* through real provider class + state store
# --------------------------------------------------------------------------- #
@pytest.fixture
def emoera_settings():
    return override_settings(
        OAUTH_PROVIDERS={
            "emoera": {
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "redirect_uri": REGISTERED_CALLBACK,
            }
        },
        OAUTH_FIRST_PARTY_ORIGINS=["http://localhost:8081"],
    )


@pytest.fixture
def fake_http(monkeypatch):
    """Stub outbound OIDC HTTP while keeping the provider's own state plumbing."""
    seen: dict = {}

    def _exchange(self, code, oidc=None):
        seen["exchange"] = {"code": code, "oidc": oidc, "redirect_uri": self.redirect_uri}
        return {"access_token": "at-emoera", "refresh_token": "rt-emoera", "expires_in": 3600}, None

    def _identity(self, raw_token, oidc=None):
        seen["identity_oidc"] = oidc
        return Identity(
            provider_user_id="emoera-sub-1",
            email="user@emoera.test",
            nickname="E时代用户",
            avatar="https://a/av.png",
        )

    monkeypatch.setattr(EmoeraProvider, "exchange_code", _exchange)
    monkeypatch.setattr(EmoeraProvider, "fetch_identity", _identity)
    return seen


def _login(client: APIClient) -> tuple[str, dict, str]:
    r = client.get(
        "/api/v1/oauth/emoera/login/",
        {
            "redirect_uri": REGISTERED_CALLBACK,
            "code_challenge": SPA_CHALLENGE,
            "code_challenge_method": "S256",
        },
    )
    assert r.status_code == 200, r.content
    url = r.json()["authorize_url"]
    q = parse_qs(urlparse(url).query)
    return url, q, q["state"][0]


@pytest.mark.django_db(transaction=True)
def test_emoera_login_full_flow_via_spa_callback(emoera_settings, fake_http):
    client = APIClient()
    with emoera_settings:
        url, q, state = _login(client)

        assert url.startswith("https://account.emoera.com/api/oauth2/authorize?")
        assert q["client_id"] == [CLIENT_ID]
        # redirect_uri 必须是 E时代 控制台登记的前端回调，而不是护照后端地址
        assert q["redirect_uri"] == [REGISTERED_CALLBACK]
        assert q["scope"] == ["openid profile email"]
        assert q["code_challenge_method"] == ["S256"]
        assert len(q["code_challenge"][0]) >= 43
        assert q["nonce"][0]

        # 浏览器被 E时代 重定向回前端 /auth/callback?code=...&state=...
        # 前端再把 code+state 交给后端（response_mode=json 直接拿护照令牌）
        r2 = client.get(
            f"/api/v1/oauth/emoera/callback/?code=e-era-code&state={state}&response_mode=json"
        )
        assert r2.status_code == 200, r2.content
        body = r2.json()
        assert body["access"] and body["refresh"] and body["passport_user_id"]

        # 后端换取令牌时带上了 state 里保存的 code_verifier/nonce 与登记回调
        assert fake_http["exchange"]["code"] == "e-era-code"
        assert fake_http["exchange"]["redirect_uri"] == REGISTERED_CALLBACK
        assert fake_http["exchange"]["oidc"]["code_verifier"]
        assert fake_http["exchange"]["oidc"]["nonce"] == q["nonce"][0]
        assert fake_http["identity_oidc"]["nonce"] == q["nonce"][0]

        user = PassportUser.objects.get(passport_id=body["passport_user_id"])
        assert OAuthAccount.objects.filter(
            user=user, provider="emoera", provider_user_id="emoera-sub-1"
        ).exists()

        r3 = client.get("/api/v1/userinfo/", HTTP_AUTHORIZATION=f"Bearer {body['access']}")
        assert r3.status_code == 200
        assert r3.json()["providers"] == ["emoera"]

        # state 一次性：重放同一回调必须失败
        r4 = client.get(
            f"/api/v1/oauth/emoera/callback/?code=e-era-code&state={state}&response_mode=json"
        )
        assert r4.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_emoera_bind_flow_returns_bound_json(emoera_settings, fake_http):
    user = PassportUser.objects.create_user(email="bind@x.com")
    client = APIClient()
    client.force_authenticate(user=user)
    with emoera_settings:
        # bind 视图从 query string 取 redirect_uri（与 GitHub 绑定一致）
        r = client.post(f"/api/v1/oauth/emoera/bind/?redirect_uri={REGISTERED_CALLBACK}")
        assert r.status_code == 200, r.content
        q = parse_qs(urlparse(r.json()["authorize_url"]).query)
        assert q["redirect_uri"] == [REGISTERED_CALLBACK]
        assert q["nonce"][0]

        r2 = client.get(
            f"/api/v1/oauth/emoera/callback/?code=e-code&state={q['state'][0]}&response_mode=json"
        )
        assert r2.status_code == 200, r2.content
        assert r2.json() == {"status": "bound", "provider": "emoera"}
        assert OAuthAccount.objects.filter(
            user=user, provider="emoera", provider_user_id="emoera-sub-1"
        ).exists()


@pytest.mark.django_db(transaction=True)
def test_emoera_callback_failure_does_not_create_user(emoera_settings, monkeypatch):
    def _boom(self, code, oidc=None):
        raise ValueError("E时代 ID Token nonce 不匹配")

    monkeypatch.setattr(EmoeraProvider, "exchange_code", _boom)
    client = APIClient()
    with emoera_settings:
        _, _, state = _login(client)
        r = client.get(
            f"/api/v1/oauth/emoera/callback/?code=x&state={state}&response_mode=json"
        )
        assert r.status_code == 502
        assert "nonce" in r.json()["error"]["message"]
        assert not PassportUser.objects.exists()
