"""
OAuth2 / OIDC providers: GitHub, WeChat, QQ, E时代通行证 (emoera).

Each provider normalizes a third-party login into a single :class:`Identity`,
which the view links to (or creates) a PassportUser. Third-party access_tokens
are encrypted before persistence (see models.OAuthAccount).

* GitHub / WeChat use authlib's OAuth2Session for the token exchange.
* QQ uses a hand-rolled exchange (non-standard urlencoded/openid-in-me quirks)
  but the same normalized Identity contract.
* E时代通行证 (emoera) is OIDC: Authorization Code + S256 PKCE + RS256 ID Token
  verified against the provider's JWKS, then UserInfo checked for sub equality.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode

import jwt
import requests
from authlib.integrations.requests_client import OAuth2Session
from django.conf import settings
from jwt.algorithms import RSAAlgorithm

from .ratelimit import pkce_s256_challenge


@dataclass
class Identity:
    provider_user_id: str
    email: str | None
    nickname: str
    avatar: str = ""


class BaseProvider(ABC):
    name: str = ""
    authorize_url: str = ""
    token_url: str = ""
    scope: str = ""
    # OIDC providers (emoera) require per-login nonce + PKCE on the authorize
    # request; prepare_oidc() mints them so the view can stash them in state.
    uses_oidc: bool = False

    def __init__(self, client_id: str, client_secret: str, redirect_uri: str) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri

    # ---- public API ------------------------------------------------------- #
    def prepare_oidc(self) -> dict:
        """Per-login OIDC secrets (stored server-side in the OAuth state)."""
        return {}

    def get_authorize_url(self, state: str, oidc: dict | None = None) -> str:
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": self.scope,
            "state": state,
        }
        if oidc:
            params["nonce"] = oidc["nonce"]
            params["code_challenge"] = oidc["code_challenge"]
            params["code_challenge_method"] = oidc.get("code_challenge_method", "S256")
        return f"{self.authorize_url}?{urlencode(params)}"

    @abstractmethod
    def exchange_code(self, code: str, oidc: dict | None = None) -> tuple[dict, datetime | None]:
        """Exchange `code` for a raw token dict + optional expires_at."""

    @abstractmethod
    def fetch_identity(self, raw_token: dict, oidc: dict | None = None) -> Identity:
        """Turn a raw token into a normalized Identity."""

    # ---- helpers ---------------------------------------------------------- #
    def _expires_at(self, token: dict) -> datetime | None:
        exp = token.get("expires_in")
        if exp:
            return datetime.now(timezone.utc) + timedelta(seconds=int(exp))
        return None


class GitHubProvider(BaseProvider):
    name = "github"
    authorize_url = "https://github.com/login/oauth/authorize"
    token_url = "https://github.com/login/oauth/access_token"
    scope = "read:user user:email"
    userinfo_url = "https://api.github.com/user"
    emails_url = "https://api.github.com/user/emails"

    def exchange_code(self, code: str, oidc: dict | None = None):
        session = OAuth2Session(
            self.client_id,
            self.client_secret,
            scope=self.scope,
            redirect_uri=self.redirect_uri,
            token_endpoint_auth_method="client_secret_post",
        )
        token = session.fetch_token(
            self.token_url, code=code, headers={"Accept": "application/json"}
        )
        return token, self._expires_at(token)

    def fetch_identity(self, raw_token: dict, oidc: dict | None = None) -> Identity:
        at = raw_token["access_token"]
        headers = {
            "Authorization": f"Bearer {at}",
            "Accept": "application/vnd.github+json",
        }
        user = requests.get(self.userinfo_url, headers=headers, timeout=10).json()
        # 邮箱只认 /user/emails 里 verified 的那条。/user 返回的公开 email 可以是
        # 任意未验证地址（谁都能把它填成别人的），而 passport 会拿这个值落库到账号
        # 上并作为找回密码的线索 —— 拿它当身份的一部分等于把邮箱交给先来者。
        email = self._verified_email(headers)
        return Identity(
            provider_user_id=str(user["id"]),
            email=email,
            nickname=user.get("login") or user.get("name") or "",
            avatar=user.get("avatar_url") or "",
        )

    def _verified_email(self, headers: dict) -> str | None:
        """GitHub 上确实归本账号所有的邮箱：优先 primary，其次任意 verified，全无则 None。"""
        try:
            emails = requests.get(self.emails_url, headers=headers, timeout=10).json()
        except Exception:  # noqa: BLE001 - 取不到邮箱就当作没有，不能编一个出来
            return None
        if not isinstance(emails, list):
            return None
        verified = [e for e in emails if isinstance(e, dict) and e.get("verified")]
        if not verified:
            return None
        primary = next((e for e in verified if e.get("primary")), verified[0])
        return primary.get("email") or None


class WeChatProvider(BaseProvider):
    name = "wechat"
    authorize_url = "https://open.weixin.qq.com/connect/qrconnect"
    token_url = "https://api.weixin.qq.com/sns/oauth2/access_token"
    scope = "snsapi_login"
    userinfo_url = "https://api.weixin.qq.com/sns/userinfo"

    def exchange_code(self, code: str, oidc: dict | None = None):
        session = OAuth2Session(
            self.client_id,
            self.client_secret,
            scope=self.scope,
            redirect_uri=self.redirect_uri,
            token_endpoint_auth_method="client_secret_post",
        )
        token = session.fetch_token(
            self.token_url, code=code, headers={"Accept": "application/json"}
        )
        return token, self._expires_at(token)

    def fetch_identity(self, raw_token: dict, oidc: dict | None = None) -> Identity:
        at = raw_token["access_token"]
        openid = raw_token.get("openid")
        unionid = raw_token.get("unionid")
        params = {"access_token": at, "openid": openid}
        data = requests.get(self.userinfo_url, params=params, timeout=10).json()
        return Identity(
            provider_user_id=unionid or openid,
            email=None,
            nickname=data.get("nickname") or "",
            avatar=data.get("headimgurl") or "",
        )


class QQProvider(BaseProvider):
    name = "qq"
    authorize_url = "https://graph.qq.com/oauth2.0/authorize"
    token_url = "https://graph.qq.com/oauth2.0/token"
    scope = "get_user_info"
    me_url = "https://graph.qq.com/oauth2.0/me"
    userinfo_url = "https://graph.qq.com/user/get_user_info"

    def exchange_code(self, code: str, oidc: dict | None = None):
        resp = requests.post(
            self.token_url,
            data={
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code": code,
                "redirect_uri": self.redirect_uri,
                "fmt": "json",
            },
            headers={"Accept": "application/json"},
            timeout=10,
        )
        # QQ ignores the Accept header and returns `text/html` even when fmt=json
        # yields a JSON body, so Content-Type is unreliable. Try JSON first, then
        # fall back to the urlencoded form.
        try:
            token = resp.json()
        except ValueError:
            token = dict(parse_qsl(resp.text))
        # QQ returns an error payload (no access_token) on failure, e.g.
        # {"error": 100007, "error_description": "client_secret error"} or the
        # urlencoded equivalent. Without this check the missing key bubbles up
        # as a misleading `KeyError: 'access_token'` 502.
        if "error" in token:
            desc = token.get("error_description") or token.get("error")
            raise ValueError(f"QQ 令牌接口返回错误: {desc}")
        return token, self._expires_at(token)

    def fetch_identity(self, raw_token: dict, oidc: dict | None = None) -> Identity:
        at = raw_token.get("access_token")
        if not at:
            raise ValueError("QQ 令牌响应缺少 access_token 字段")
        me_text = requests.get(
            self.me_url, params={"access_token": at, "fmt": "json"}, timeout=10
        ).text
        openid = self._parse_openid(me_text)
        params = {
            "access_token": at,
            "oauth_consumer_key": self.client_id,
            "openid": openid,
        }
        data = requests.get(self.userinfo_url, params=params, timeout=10).json()
        return Identity(
            provider_user_id=openid,
            email=None,
            nickname=data.get("nickname") or "",
            avatar=data.get("figureurl_qq_2") or data.get("figureurl_qq_1") or "",
        )

    @staticmethod
    def _parse_openid(text: str) -> str:
        text = text.strip()
        if text.startswith("callback("):
            j = text[text.index("{") : text.rindex("}") + 1]
            return json.loads(j)["openid"]
        return json.loads(text)["openid"]


class EmoeraProvider(BaseProvider):
    """E时代通行证（account.emoera.com）OIDC 登录。

    授权码流程 + S256 PKCE + RS256 ID Token：ID Token 按 JWKS 验签并校验
    iss / aud / exp / iat / nonce，再用 access_token 拉 UserInfo 并核对 sub
    一致后才当作登录身份。端点与 issuer 取自
    https://accountapi.emoera.com/api/.well-known/openid-configuration
    """

    name = "emoera"
    authorize_url = "https://account.emoera.com/api/oauth2/authorize"
    token_url = "https://accountapi.emoera.com/api/oidc/token"
    userinfo_url = "https://accountapi.emoera.com/api/oidc/userinfo"
    jwks_url = "https://accountapi.emoera.com/api/oidc/jwks"
    issuer = "https://accountapi.emoera.com/api"
    scope = "openid profile email"
    uses_oidc = True

    HTTP_TIMEOUT = 10
    JWKS_TTL = 300
    JWKS_MAX_BYTES = 64 * 1024
    MIN_RSA_KEY_BITS = 2048

    def prepare_oidc(self) -> dict:
        verifier = secrets.token_urlsafe(64)  # 86 chars, RFC 7636 allows 43..128
        return {
            "code_verifier": verifier,
            "code_challenge": pkce_s256_challenge(verifier),
            "code_challenge_method": "S256",
            "nonce": secrets.token_urlsafe(32),
        }

    def exchange_code(self, code: str, oidc: dict | None = None):
        oidc = oidc or {}
        verifier = oidc.get("code_verifier")
        if not verifier:
            raise ValueError("E时代登录缺少 PKCE code_verifier")
        resp = requests.post(
            self.token_url,
            data={
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code": code,
                "redirect_uri": self.redirect_uri,
                "code_verifier": verifier,
            },
            headers={"Accept": "application/json"},
            timeout=self.HTTP_TIMEOUT,
        )
        try:
            token = resp.json()
        except ValueError:
            token = dict(parse_qsl(resp.text))
        if not isinstance(token, dict):
            raise ValueError(f"E时代令牌接口返回异常（HTTP {resp.status_code}）")
        if resp.status_code >= 400 or token.get("error") or "access_token" not in token:
            desc = (
                token.get("error_description")
                or token.get("message")
                or token.get("error")
                or f"HTTP {resp.status_code}"
            )
            raise ValueError(f"E时代令牌接口返回错误: {desc}")
        return token, self._expires_at(token)

    def fetch_identity(self, raw_token: dict, oidc: dict | None = None) -> Identity:
        oidc = oidc or {}
        id_token = raw_token.get("id_token")
        if not id_token:
            raise ValueError("E时代令牌响应缺少 id_token 字段")
        claims = self._verify_id_token(id_token, nonce=str(oidc.get("nonce") or ""))

        at = raw_token.get("access_token")
        resp = requests.get(
            self.userinfo_url,
            headers={"Authorization": f"Bearer {at}", "Accept": "application/json"},
            timeout=self.HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            raise ValueError(f"E时代 UserInfo 接口返回 HTTP {resp.status_code}")
        try:
            info = resp.json()
        except ValueError as exc:
            raise ValueError("E时代 UserInfo 响应不是合法 JSON") from exc
        if not isinstance(info, dict):
            raise ValueError("E时代 UserInfo 响应格式异常")

        sub = str(claims.get("sub") or "")
        if not sub or str(info.get("sub") or "") != sub:
            raise ValueError("E时代 UserInfo sub 与 ID Token sub 不一致")

        nickname = (
            info.get("name")
            or info.get("nickname")
            or info.get("username")
            or claims.get("name")
            or ""
        )
        email = info.get("email") or claims.get("email") or None
        return Identity(
            provider_user_id=sub,
            email=email if isinstance(email, str) else None,
            nickname=str(nickname)[:64],
            avatar=str(info.get("picture") or info.get("avatar") or ""),
        )

    # ---- OIDC ID Token verification --------------------------------------- #
    def _verify_id_token(self, id_token: str, *, nonce: str) -> dict:
        if not nonce:
            raise ValueError("缺少 OIDC nonce，无法校验 ID Token")
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise ValueError("E时代 ID Token 格式无效") from exc
        # 只信任客户端登记的算法：拒绝 HS256 等任何其他 alg，不降级。
        if header.get("alg") != "RS256":
            raise ValueError("E时代 ID Token 签名算法必须为 RS256")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise ValueError("E时代 ID Token 缺少 kid")
        key = self._signing_key(kid)
        try:
            claims = jwt.decode(
                id_token,
                key=key,
                algorithms=["RS256"],
                audience=self.client_id,
                issuer=self.issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise ValueError(f"E时代 ID Token 校验失败: {exc}") from exc
        if claims.get("nonce") != nonce:
            raise ValueError("E时代 ID Token nonce 不匹配")
        iat, exp = claims.get("iat"), claims.get("exp")
        if not isinstance(iat, (int, float)) or not isinstance(exp, (int, float)) or iat > exp:
            raise ValueError("E时代 ID Token iat/exp 不合理")
        return claims

    def _signing_key(self, kid: str):
        jwk = self._find_jwk(self._jwks_keys(), kid)
        if jwk is None:
            # 未知 kid 可能是轮换后的新公钥：强制刷新一次 JWKS 再找。
            jwk = self._find_jwk(self._jwks_keys(force_refresh=True), kid)
        if jwk is None:
            raise ValueError(f"E时代 JWKS 中找不到 kid={kid}")
        if jwk.get("kty") != "RSA" or jwk.get("use") != "sig" or jwk.get("alg") != "RS256":
            raise ValueError("E时代 JWKS 公钥属性不符合预期（kty=RSA use=sig alg=RS256）")
        try:
            key = RSAAlgorithm.from_jwk(json.dumps(jwk))
        except Exception as exc:  # noqa: BLE001
            raise ValueError("E时代 JWKS 公钥解析失败") from exc
        if getattr(key, "key_size", 0) < self.MIN_RSA_KEY_BITS:
            raise ValueError("E时代 JWKS RSA 公钥长度不足 2048 位")
        return key

    @staticmethod
    def _find_jwk(keys: list, kid: str) -> dict | None:
        for entry in keys or []:
            if isinstance(entry, dict) and entry.get("kid") == kid:
                return entry
        return None

    def _jwks_keys(self, *, force_refresh: bool = False) -> list:
        now = time.monotonic()
        if not force_refresh:
            with _JWKS_LOCK:
                cached = _JWKS_CACHE.get(self.jwks_url)
            if cached and now - cached[0] < self.JWKS_TTL:
                return cached[1]
        resp = requests.get(
            self.jwks_url,
            headers={"Accept": "application/json"},
            timeout=self.HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            raise ValueError(f"E时代 JWKS 拉取失败: HTTP {resp.status_code}")
        text = resp.text or ""
        if len(text.encode("utf-8")) > self.JWKS_MAX_BYTES:
            raise ValueError("E时代 JWKS 响应过大")
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ValueError("E时代 JWKS 响应不是合法 JSON") from exc
        keys = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(keys, list):
            raise ValueError("E时代 JWKS 响应缺少 keys")
        with _JWKS_LOCK:
            _JWKS_CACHE[self.jwks_url] = (time.monotonic(), keys)
        return keys


# Module-level JWKS cache: url -> (fetched_at_monotonic, keys). Keyed by URL so
# tests / key rotations can invalidate by clearing it.
_JWKS_CACHE: dict[str, tuple[float, list]] = {}
_JWKS_LOCK = threading.Lock()


def is_provider_configured(name: str) -> bool:
    """True only when BOTH client_id and client_secret are present for `name`.

    Lets the login view fail fast with a clear error instead of silently
    bouncing the user to the provider with a bogus client_id (which just yields
    a confusing "client_id invalid" page on the provider side).
    """
    cfg = settings.OAUTH_PROVIDERS.get(name)
    if not cfg:
        return False
    return bool(cfg.get("client_id")) and bool(cfg.get("client_secret"))


_PROVIDER_CLIENT_ID_ENV = {
    "github": "GITHUB_CLIENT_ID",
    "wechat": "WECHAT_CLIENT_ID",
    "qq": "QQ_CLIENT_ID",
    "emoera": "EMOERA_CLIENT_ID",
}


def configured_provider_env_var(name: str) -> str:
    """The env var a developer should set to configure `name`."""
    return _PROVIDER_CLIENT_ID_ENV.get(name, f"{name.upper()}_CLIENT_ID")


REGISTRY = {
    "github": GitHubProvider,
    "wechat": WeChatProvider,
    "qq": QQProvider,
    "emoera": EmoeraProvider,
}

# Human-readable labels for the account-binding UI (§9.2). Frontend may keep
# its own map, but returning them server-side keeps one source of truth.
PROVIDER_LABELS = {
    "github": "GitHub",
    "wechat": "微信",
    "qq": "QQ",
    "emoera": "E时代通行证",
}


def default_redirect_uri(provider: str) -> str:
    # 在第三方开放平台单独登记的固定回调地址优先（如 E时代通行证要求
    # redirect_uri 与控制台登记值完全一致，且落在护照前端 /auth/callback）。
    cfg = settings.OAUTH_PROVIDERS.get(provider) or {}
    if cfg.get("redirect_uri"):
        return cfg["redirect_uri"]
    base = settings.PASSPORT_OAUTH_REDIRECT_BASE.rstrip("/")
    uri = f"{base}/{provider}/callback/"
    # QQ 互联（腾讯开放平台）的回调地址校验器拒绝以 "/" 结尾的 URL，
    # 因此对 qq 去掉尾斜杠以通过控制台校验；Django 侧已同时接受带/不带斜杠。
    if provider == "qq":
        uri = uri.rstrip("/")
    return uri


def get_provider(name: str, redirect_uri: str | None = None) -> BaseProvider | None:
    cfg = settings.OAUTH_PROVIDERS.get(name)
    cls = REGISTRY.get(name)
    if not cfg or not cls:
        return None
    return cls(
        client_id=cfg["client_id"],
        client_secret=cfg["client_secret"],
        redirect_uri=redirect_uri or default_redirect_uri(name),
    )
